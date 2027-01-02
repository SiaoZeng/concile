import { archiveButton } from './work_archive';
import { instanceAction } from './actions';
import { accessControls } from './header';
import { avatar, roomDesign } from './visual';
import { contextEditor, contextRows, type ContextRow, saveContextRows } from './context_profiles';
import { getLocale, isSharedKey, localizedAccessModeOption, localizedProviderLabel, t } from './i18n';
import { D, H, S, ST, store } from './state';
import {
  ALL_PROVIDERS,
  type DriverConfigField,
  type DriverDescriptor,
  type InstanceActionArgs,
  type InstanceEnvEntry,
  type ModelEntry,
  type ProviderCatalog,
  type ProviderId,
  type ProviderInstance,
  type SeatConfig,
} from './types';
import {
  confirmDialog,
  deriveModelHandleBase,
  isAutoDerivedHandle,
  isSeatHandleLocked,
  matchesDerivedHandle,
  mk,
  pickUniqueHandle,
  providerBadgeMeta,
  RESERVED_SEAT_HANDLES,
  sanitizeHandleInput,
  showToast,
  stripModelPath,
} from './utils';

function hermesModelKey(m: Pick<ModelEntry, 'profile' | 'hermesProvider' | 'id'>): string {
  return JSON.stringify([m.profile || 'default', m.hermesProvider || '', m.id || '']);
}

// Keep the requested CLI token as the option value. Its current label can change on refresh.
function claudeModelNote(m?: ModelEntry): string {
  if (m?.verification === 'incompatible' && m.minCliVersion) {
    return t('provider.modelIncompatible', { version: m.minCliVersion });
  }
  const mode = m?.selection === 'alias' ? t('provider.modelAuto') :
    m?.selection === 'pinned' ? t('provider.modelPinned') : '';
  return [mode, m?.verification !== 'listed' && t('provider.modelUnverified')].filter(Boolean).join(' · ');
}

function firstSelectable(cat?: ProviderCatalog): ModelEntry | undefined {
  return cat?.models?.find(m => m.verification === 'listed') ||
    cat?.models?.find(m => m.verification !== 'incompatible');
}

// Compact catalogs hoist repeated effort fields. An explicit empty list still means no effort control.
function modelEffort(m: ModelEntry | undefined, cat: ProviderCatalog | undefined, fallback: string, current?: string): string {
  const levels = m?.efforts ?? cat?.defaultEfforts;
  const def = m?.defaultEffort || cat?.defaultEffort || fallback;
  if (current && (!m || levels?.includes(current) || (!m.selection && !levels?.length))) return current;
  return m?.selection && levels && !levels.includes(def) ? levels[0] || 'default' : def;
}

function findActiveModelEntry(cfg: SeatConfig, models: ModelEntry[]): ModelEntry | undefined {
  if (cfg.provider !== 'hermes') {
    return models.find((m) => m.id === cfg.model);
  }
  const prof = cfg.profile || 'default';
  const hp = cfg.hermes_provider || '';
  const mid = cfg.model || '';
  const exact = models.find(
    (m) => (m.profile || 'default') === prof && (m.hermesProvider || '') === hp && (m.id || '') === mid,
  );
  if (exact) return exact;
  if (!mid) {
    return models.find((m) => (m.profile || 'default') === prof && !m.id);
  }
  if (!hp) {
    return (
      models.find((m) => (m.profile || 'default') === prof && m.id === mid) ||
      models.find((m) => m.id === mid) ||
      models.find((m) => (m.profile || 'default') === prof && !m.id && m.resolvedModel === stripModelPath(mid))
    );
  }
  return undefined;
}

// ------------------------------------------------------------ provider instances (plan A.1 / A.2, tasks 3I / 3K)

/** Mirrors `concile/providers/env.py` (`SECRET_NAME_RE`, `ENV_NAME_RE`, `parse_ref`); the server stays authoritative. */
export const SECRET_NAME_RE = /(key|token|secret|password|passwd|credential)/i;
const ENV_NAME_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;
const SECRET_REF_RE = /^(?:env:[A-Za-z_][A-Za-z0-9_]*|keychain:[^\x00-\x1f:]{1,255}:[^\x00-\x1f:]{1,255})$/;
/** Mirrors `concile/providers/openai_http/config.py` `_SECRET_HEADER_RE` (server stays authoritative). */
const SECRET_HEADER_RE = /(auth|cookie|key|token|secret|password|passwd|credential|session|signature)/i;
export const INSTANCE_ID_RE = /^[a-z0-9][a-z0-9_-]{0,47}$/;
const MAX_ENV_ROWS = 64;
const REF_PLACEHOLDER = 'env:NAME | keychain:SERVICE:ACCOUNT';

export const isSecretName = (name: string): boolean => SECRET_NAME_RE.test(name);
export const isSecretRef = (ref: string): boolean => SECRET_REF_RE.test(ref);

/**
 * Editor description of `driver` from the catalog's driver schemas (`providerDrivers`, declared next to the
 * validators in `concile/providers/drivers.py`). An unknown driver gets no config fields (its stored config is
 * saved back unchanged) and leaves the env overlay to the server.
 */
export function driverForm(driver: string, drivers: readonly DriverDescriptor[] | undefined): DriverDescriptor {
  return drivers?.find((d) => d.driver === driver) || { driver, label: driver, multi_instance: false, env_overlay: true, fields: [] };
}

/**
 * Text of a message key the server names (driver schema `label_key` / `help_key`, `instance.reason.<code>` of
 * `concile/providers/instances.py` `REASON_CODES`): only keys of the shared catalog (`concile/i18n_shared.json`)
 * render, anything else falls back to the field name or the server's English detail.
 */
const serverText = (key: string | undefined, fallback: string): string =>
  key && isSharedKey(key) ? t(key) : fallback;

export const fieldLabel = (f: DriverConfigField): string => serverText(f.label_key, f.name);

function optionLabel(field: DriverConfigField, value: string): string {
  if (field.name !== 'compaction_strategy') return value;
  switch (value) {
    case 'hybrid': return t('instance.compactHybrid');
    case 'provider_managed': return t('instance.compactProvider');
    case 'concile_managed': return t('instance.compactConcile');
    default: return value;
  }
}

/** Localized text of a server reason code (`instance.reason.<code>`), else the server's English detail. */
export const reasonText = (code: string | undefined, detail: string | undefined): string =>
  serverText(`instance.reason.${code || ''}`, detail || '');

/** Editable text of a stored config value for the field's control. */
function fieldText(f: DriverConfigField, v: any): string {
  if (f.kind === 'context') return '';
  if (f.kind === 'bool') return v === true ? 'true' : 'false';
  if (f.kind === 'lines') return Array.isArray(v) ? v.join('\n') : '';
  if (f.kind === 'headers') {
    return v && typeof v === 'object' ? Object.entries(v).map(([k, x]) => `${k}: ${String(x)}`).join('\n') : '';
  }
  return v == null ? '' : String(v);
}

export interface EnvRow {
  name: string;
  ref: boolean;
  text: string;
  /** The stored value looked like a secret and was withheld: saving needs a reference (or removing the row). */
  redacted?: boolean;
}

export interface InstanceDraft {
  isNew: boolean;
  isDefault: boolean;
  instance_id: string;
  driver: string;
  form: DriverDescriptor;
  label: string;
  enabled: boolean;
  /** Stored config; keys the form does not edit are saved unchanged. */
  base: Record<string, any>;
  fields: Record<string, string>;
  context: ContextRow[];
  env: EnvRow[];
}

export function newInstanceDraft(form: DriverDescriptor, prev?: InstanceDraft): InstanceDraft {
  const fields: Record<string, string> = {};
  for (const f of form.fields) fields[f.name] = fieldText(f, f.default);
  return {
    isNew: true,
    isDefault: false,
    instance_id: prev?.instance_id || '',
    driver: form.driver,
    form,
    label: prev?.label || '',
    enabled: true,
    base: {},
    fields,
    context: contextRows(undefined),
    env: [],
  };
}

export function draftFromInstance(inst: ProviderInstance, form: DriverDescriptor): InstanceDraft {
  const base: Record<string, any> = { ...(inst.config || {}) };
  const fields: Record<string, string> = {};
  // Built-in instances only allow local compaction policy changes. Keep adapter and environment locked.
  if (inst.default) form = {
    ...form,
    fields: form.fields.filter((f) => (f.name === 'compaction_strategy' && f.kind === 'select') ||
      (f.name === 'context_profiles' && f.kind === 'context')),
    env_overlay: false,
  };
  for (const f of form.fields) fields[f.name] = fieldText(f, base[f.name] ?? (f.kind === 'select' ? f.default : undefined));
  return {
    isNew: false,
    isDefault: inst.default,
    instance_id: inst.instance_id,
    driver: inst.driver,
    form,
    label: inst.label,
    enabled: inst.enabled,
    base,
    fields,
    context: contextRows(base.context_profiles),
    env: (inst.env || []).map((e) =>
      e.redacted
        ? { name: e.name, ref: true, text: '', redacted: true }
        : { name: e.name, ref: e.ref !== undefined, text: e.ref ?? e.value ?? '' },
    ),
  };
}

export type InstanceSaveResult = { args: InstanceActionArgs } | { error: string; focus: string };

/**
 * The `instance_action` `save` arguments of a draft, or the first validation error (`focus` names the field).
 * The form follows the driver's config schema; secret-like env names and `ref` fields accept only `env:` /
 * `keychain:` references, credential-like header names are refused (secrets go through `api_key_ref`), and a
 * withheld secret-looking value must be replaced by a reference. Error messages name fields and env names
 * only, never a value.
 */
export function buildInstanceSave(d: InstanceDraft, existingIds: readonly string[]): InstanceSaveResult {
  const fail = (error: string, focus: string): InstanceSaveResult => ({ error, focus });
  const id = d.instance_id.trim().toLowerCase();
  if (!INSTANCE_ID_RE.test(id)) return fail(t('instance.err.id'), 'id');
  if (d.isNew && existingIds.includes(id)) return fail(t('instance.err.idTaken', { id }), 'id');
  const args: InstanceActionArgs = {
    subaction: 'save',
    instance_id: id,
    driver: d.driver,
    label: d.label.trim().slice(0, 60),
    enabled: d.enabled,
  };
  if (d.isDefault && !d.form.fields.length) return { args };
  const config: Record<string, any> = d.isDefault ? {} : { ...d.base };
  for (const f of d.form.fields) {
    const raw = (d.fields[f.name] || '').trim();
    const focus = `f:${f.name}`;
    const label = fieldLabel(f);
    delete config[f.name];
    if (f.kind === 'context') {
      const result = saveContextRows(d.context);
      if (!result.profiles) return fail(result.error, result.focus);
      if (Object.keys(result.profiles).length) config[f.name] = result.profiles;
      continue;
    }
    if (f.kind === 'bool') {
      config[f.name] = raw === 'true';
      continue;
    }
    if (!raw) {
      if (f.required) return fail(t('instance.err.required', { field: label }), focus);
      continue; // omitted: the server fills in the driver default
    }
    if (f.kind === 'url' && !/^https?:\/\/\S+$/i.test(raw)) return fail(t('instance.err.url', { field: label }), focus);
    if (f.kind === 'ref' && !isSecretRef(raw)) return fail(t('instance.err.secretRef', { name: label }), focus);
    if (f.kind === 'int') {
      const n = Number(raw);
      if (!Number.isFinite(n)) return fail(t('instance.err.number', { field: label }), focus);
      config[f.name] = n;
    } else if (f.kind === 'lines') {
      config[f.name] = raw.split('\n').map((x) => x.trim()).filter(Boolean);
    } else if (f.kind === 'headers') {
      const headers: Record<string, string> = {};
      for (const line of raw.split('\n')) {
        if (!line.trim()) continue;
        const at = line.indexOf(':');
        const name = at > 0 ? line.slice(0, at).trim() : '';
        const value = line.slice(at + 1).trim();
        if (!/^[A-Za-z0-9-]+$/.test(name)) return fail(t('instance.err.header'), focus);
        // Mirrors the openai_http driver: credential-like headers are refused outright, the only secret
        // channel is the `api_key_ref` reference (sent as `Authorization: Bearer`).
        if (isSecretName(name) || SECRET_HEADER_RE.test(name)) {
          return fail(t('instance.err.secretHeader', { name }), focus);
        }
        headers[name] = value;
      }
      config[f.name] = headers;
    } else {
      config[f.name] = raw;
    }
  }
  args.config = config;
  if (!d.form.env_overlay) return { args };
  const env: InstanceEnvEntry[] = [];
  const seen = new Set<string>();
  for (let i = 0; i < d.env.length; i++) {
    const row = d.env[i];
    if (!row) continue;
    const name = row.name.trim();
    const text = row.text.trim();
    if (!name && !text) continue;
    if (!ENV_NAME_RE.test(name)) return fail(t('instance.err.envName'), `envn:${i}`);
    if (name.toUpperCase().startsWith('CONCILE_')) return fail(t('instance.err.envInternal', { name }), `envn:${i}`);
    if (seen.has(name)) return fail(t('instance.err.envDup', { name }), `envn:${i}`);
    seen.add(name);
    if (row.redacted && !text) return fail(t('instance.err.redacted', { name }), `env:${i}`);
    if (row.ref || isSecretName(name)) {
      if (!isSecretRef(text)) return fail(t(isSecretName(name) ? 'instance.err.secretRef' : 'instance.err.ref', { name }), `env:${i}`);
      env.push({ name, ref: text });
    } else {
      env.push({ name, value: row.text });
    }
  }
  if (env.length > MAX_ENV_ROWS) return fail(t('instance.err.envMax', { max: MAX_ENV_ROWS }), 'envadd');
  args.env = env;
  return { args };
}

/** Instances a seat of `provider` can run on: its default instance, then the custom instances of its driver. */
export function seatInstanceChoices(provider: string, list: readonly ProviderInstance[]): ProviderInstance[] {
  const def = list.find((i) => i.instance_id === provider);
  return def ? [def, ...list.filter((i) => !i.default && i.driver === def.driver)] : [];
}

/** Models of a seat: its non-default instance's own listing when it has one, else the provider's catalog models. */
export function seatModels(cfg: Pick<SeatConfig, 'provider' | 'instance'>, providerModels: ModelEntry[],
                           list: readonly ProviderInstance[]): ModelEntry[] {
  const iid = cfg.instance || '';
  const inst = iid && iid !== cfg.provider ? list.find((i) => i.instance_id === iid && !i.default) : undefined;
  return inst?.models?.length ? inst.models : providerModels;
}

const instanceUsable = (i: ProviderInstance): boolean => i.enabled && i.available;

function instanceProblem(i: ProviderInstance): string {
  return i.enabled
    ? t('instance.status.unavailable', { reason: reasonText(i.reason_code, i.reason) })
    : t('instance.status.disabled');
}

const driverLabel = (driver: string): string =>
  driver === 'openai_http' ? t('instance.driver.openai_http') : localizedProviderLabel(driver);

/** The catalog's instances (`providerInstances`, null until the catalog is loaded) and driver schemas. */
const catalogInstances = (): ProviderInstance[] | null => (ST.catalog ? ST.catalog.providerInstances || [] : null);
const catalogDrivers = (): DriverDescriptor[] => ST.catalog?.providerDrivers || [];

// Panel-local state: the open editor draft and the error / focus to restore.
let instError = '';
let instErrorField = '';
let instDraft: InstanceDraft | null = null;
let instOpen = false;
let instRev = 0;
let instFocus = '';

/** Card look of the seat cards without their class (`.seat-cfg-card` selects seat cards only). */
function instanceBox<T extends HTMLElement>(el: T): T {
  Object.assign(el.style, {
    background: 'var(--color-background-primary)',
    border: '1px solid var(--color-border-primary)',
    borderRadius: '9px',
    padding: '8px 10px',
    display: 'flex',
    flexDirection: 'column',
    gap: '6px',
    minWidth: '0',
  });
  return el;
}

function rerenderInstances(): void {
  instRev++;
  updateProviderPanel();
}

/** Run a mutating `instance_action`; its reply refreshes the catalog's instance list at once. */
async function runInstanceAction(args: InstanceActionArgs, onOk?: () => void): Promise<void> {
  try {
    await instanceAction(args);
    instError = '';
    instErrorField = '';
    onOk?.();
  } catch (err: any) {
    instError = String(err?.message || err);
    instErrorField = '';
  }
  rerenderInstances(); // the user's own button / checkbox: show the result at once
  // Seat policies follow the instance state (enabled / available): pull a fresh snapshot.
  if (ST.currentRoom) void H.fetchState(ST.currentRoom.room_id);
}

function buildSeatInstanceField(cfg: SeatConfig, locked: boolean, onPick: (instanceId: string) => void): HTMLElement | null {
  const instances = catalogInstances();
  if (!instances) return null;
  const cur = cfg.instance || cfg.provider;
  const choices = seatInstanceChoices(cfg.provider, instances);
  if (choices.length < 2 && cur === cfg.provider) return null;
  if (!choices.some((c) => c.instance_id === cur)) {
    choices.push({ instance_id: cur, driver: '', label: cur, enabled: true, default: false, available: false, reason_code: 'unknown_instance' });
  }
  const field = mk('label', 'seat-cfg-field');
  field.style.gridColumn = '1 / -1';
  field.appendChild(mk('span', '', t('instance.seatLabel')));
  const sel = mk('select', 'cfg-select');
  sel.disabled = locked;
  sel.dataset.seatInstance = cfg.handle;
  sel.setAttribute('aria-label', `@${cfg.handle} ${t('instance.seatLabel')}`);
  for (const c of choices) {
    const name = c.default ? t('instance.seatDefault', { label: c.label }) : `${c.label} (${c.instance_id})`;
    const opt = mk('option', '', instanceUsable(c) ? name : `${name} — ${instanceProblem(c)}`);
    opt.value = c.instance_id;
    opt.disabled = !instanceUsable(c);
    if (c.instance_id === cur) {
      opt.selected = true;
      sel.title = locked ? t('provider.handleLockedTitle') : opt.textContent || '';
    }
    sel.appendChild(opt);
  }
  sel.onchange = () => onPick(sel.value);
  field.appendChild(sel);
  return field;
}

function buildInstanceRow(inst: ProviderInstance): HTMLLIElement {
  const li = mk('li', 'seat-cfg-top');
  li.dataset.instanceId = inst.instance_id;
  li.style.flexWrap = 'wrap';
  const cb = mk('input');
  cb.type = 'checkbox';
  cb.checked = inst.enabled;
  cb.dataset.ifocus = `on:${inst.instance_id}`;
  cb.setAttribute('aria-label', t('instance.enable', { label: inst.label }));
  cb.onchange = () => {
    instFocus = `on:${inst.instance_id}`;
    void runInstanceAction({ subaction: 'enable', instance_id: inst.instance_id, enabled: cb.checked });
  };
  const name = mk('strong', '', inst.label);
  const id = mk('code', '', inst.default ? `${inst.instance_id} · ${t('instance.default')}` : inst.instance_id);
  const status = mk(
    'span',
    'provider-badge',
    !inst.enabled ? t('instance.status.disabled') : inst.available ? t('instance.status.ready') : t('access.unavailable'),
  );
  status.dataset.status = !inst.enabled ? 'disabled' : inst.available ? 'ready' : 'unavailable';
  // Built-ins can share a driver (OpenCode and Hermes both use ACP).
  // Custom instance IDs are user-defined, so use the driver for those.
  li.append(cb, avatar(inst.default ? inst.instance_id : inst.driver), name, id, status);
  // Every state is editable (3K): a disabled or broken instance comes with its displayable config and env.
  const edit = mk('button', 'btn btn-xs', t('instance.edit'));
  edit.style.marginLeft = 'auto';
  edit.dataset.ifocus = `ed:${inst.instance_id}`;
  edit.title = t('instance.editTitle', { id: inst.instance_id });
  edit.setAttribute('aria-label', t('instance.editTitle', { id: inst.instance_id }));
  edit.onclick = () => {
    instDraft = draftFromInstance(inst, driverForm(inst.driver, catalogDrivers()));
    instError = '';
    instFocus = 'label';
    rerenderInstances();
  };
  li.appendChild(edit);
  if (!inst.default) {
    const del = mk('button', 'btn btn-xs btn-danger', t('instance.delete'));
    del.setAttribute('aria-label', t('instance.deleteLabel', { id: inst.instance_id }));
    del.onclick = async () => {
      const ok = await confirmDialog({
        title: t('instance.deleteTitle', { id: inst.instance_id }),
        body: t('instance.deleteBody'),
        confirmLabel: t('instance.delete'),
        danger: true,
      });
      if (!ok) return;
      instFocus = 'new';
      void runInstanceAction({ subaction: 'delete', instance_id: inst.instance_id }, () => {
        if (instDraft?.instance_id === inst.instance_id) instDraft = null;
        showToast(t('instance.deleted', { id: inst.instance_id }));
      });
    };
    li.appendChild(del);
  }
  const warn = (text: string, detail: string | undefined, kind: string) => {
    const why = mk('div', 'seat-policy-warn', text);
    why.style.flexBasis = '100%';
    why.dataset.reason = kind;
    if (detail) why.title = detail; // the server's English detail, for diagnosis
    li.appendChild(why);
  };
  if (inst.reason_code && inst.reason_code !== 'disabled') {
    warn(t('instance.status.unavailable', { reason: reasonText(inst.reason_code, inst.reason) }), inst.reason, inst.reason_code);
  }
  if (inst.models_reason_code) {
    warn(t('instance.modelsProblem', { reason: reasonText(inst.models_reason_code, inst.models_reason) }),
      inst.models_reason, inst.models_reason_code);
  }
  return li;
}

function buildInstanceEditor(d: InstanceDraft, errEl: HTMLElement): HTMLFormElement {
  const form = instanceBox(mk('form', 'inst-editor'));
  form.noValidate = true;
  form.setAttribute('aria-label', d.isNew ? t('instance.newTitle') : t('instance.editTitle', { id: d.instance_id }));
  const cancel = () => {
    instDraft = null;
    instError = '';
    instFocus = d.isNew ? 'new' : `ed:${d.instance_id}`;
    rerenderInstances();
  };
  form.onkeydown = (e) => {
    if (e.key === 'Escape') {
      e.preventDefault();
      cancel();
    }
  };
  const grid = mk('div', 'seat-cfg-grid');
  // A field is `label > span + control`; a schema help text sits next to the label (not inside it, so it
  // stays out of the control's accessible name) and is linked with `aria-describedby`.
  const field = (label: string, ctl: HTMLElement, focus: string, wide = false, help = '') => {
    const lab = mk('label', 'seat-cfg-field');
    const wrap: HTMLElement = help ? mk('div', 'seat-cfg-field') : lab;
    if (wide) wrap.style.gridColumn = '1 / -1';
    ctl.dataset.ifocus = focus;
    const described: string[] = [];
    if (instError && instErrorField === focus) {
      ctl.setAttribute('aria-invalid', 'true');
      described.push('inst-error');
    }
    lab.append(mk('span', '', label), ctl);
    if (help) {
      lab.style.display = 'contents';
      const hint = mk('div', 'seat-policy-note', help);
      hint.id = `inst-help-${focus.replace(/[^a-z0-9_-]/gi, '_')}`;
      wrap.append(lab, hint);
      described.push(hint.id);
    }
    if (described.length) ctl.setAttribute('aria-describedby', described.join(' '));
    grid.appendChild(wrap);
  };
  const textInput = (value: string, onInput: (v: string) => void) => {
    const el = mk('input', 'cfg-select');
    el.type = 'text';
    el.value = value;
    el.autocomplete = 'off';
    el.spellcheck = false;
    el.oninput = () => onInput(el.value);
    return el;
  };
  if (d.isNew) {
    const id = textInput(d.instance_id, (v) => { d.instance_id = v; });
    id.maxLength = 48;
    id.required = true;
    field(t('instance.field.id'), id, 'id');
    const drv = mk('select', 'cfg-select');
    for (const k of catalogDrivers().filter((x) => x.multi_instance)) {
      const opt = mk('option', '', driverLabel(k.driver));
      opt.value = k.driver;
      opt.selected = k.driver === d.driver;
      drv.appendChild(opt);
    }
    drv.onchange = () => {
      instDraft = newInstanceDraft(driverForm(drv.value, catalogDrivers()), d);
      instFocus = 'driver';
      rerenderInstances();
    };
    field(t('instance.field.driver'), drv, 'driver');
  }
  const label = textInput(d.label, (v) => { d.label = v; });
  label.maxLength = 60;
  field(t('instance.field.label'), label, 'label', !d.isNew);
  form.appendChild(grid);
  if (d.isDefault && !d.form.fields.length) {
    form.appendChild(mk('div', 'seat-policy-note', t('instance.defaultLocked')));
  } else {
    // One control per schema field (`providerDrivers[].fields`, declared in concile/providers/drivers.py).
    for (const f of d.form.fields) {
      if (f.kind === 'context') {
        const models = ST.catalog?.providers?.[d.driver as ProviderId]?.models || [];
        grid.append(contextEditor(d.context, d.driver === 'codex', models.map((m) => m.id),
          fieldLabel(f), serverText(f.help_key, ''), instError ? instErrorField : '', (focus) => {
            instError = '';
            instFocus = focus;
            rerenderInstances();
          }));
        continue;
      }
      const val = d.fields[f.name] || '';
      const set = (v: string) => { d.fields[f.name] = v; };
      let ctl: HTMLElement;
      if (f.kind === 'select') {
        const sel = mk('select', 'cfg-select');
        for (const o of f.enum || []) {
          const opt = mk('option', '', optionLabel(f, o));
          opt.value = o;
          opt.selected = o === val;
          sel.appendChild(opt);
        }
        sel.onchange = () => set(sel.value);
        ctl = sel;
      } else if (f.kind === 'lines' || f.kind === 'headers') {
        const ta = mk('textarea', 'cfg-select');
        ta.rows = 2;
        ta.value = val;
        ta.spellcheck = false;
        ta.oninput = () => set(ta.value);
        ctl = ta;
      } else if (f.kind === 'bool') {
        const cb = mk('input');
        cb.type = 'checkbox';
        cb.checked = val === 'true';
        cb.style.alignSelf = 'flex-start';
        cb.onchange = () => set(cb.checked ? 'true' : 'false');
        ctl = cb;
      } else {
        const inp = textInput(val, set);
        if (f.kind === 'url') inp.type = 'url';
        if (f.kind === 'int') {
          inp.type = 'number';
          inp.inputMode = 'numeric';
        }
        if (f.kind === 'ref') inp.placeholder = REF_PLACEHOLDER;
        inp.required = Boolean(f.required);
        ctl = inp;
      }
      const help = serverText(f.help_key, '');
      field(fieldLabel(f), ctl, `f:${f.name}`, f.kind === 'lines' || f.kind === 'headers' || f.name === 'compaction_strategy', help);
    }
    if (d.form.env_overlay) form.appendChild(buildEnvEditor(d));
  }
  form.appendChild(errEl);
  const actions = mk('div', 'seat-cfg-top');
  const save = mk('button', 'btn btn-primary btn-xs', t('instance.save'));
  save.type = 'submit';
  const cancelBtn = mk('button', 'btn btn-xs', t('instance.cancel'));
  cancelBtn.onclick = cancel;
  actions.append(save, cancelBtn);
  form.appendChild(actions);
  form.onsubmit = (e) => {
    e.preventDefault();
    const list = catalogInstances() || [];
    const res = buildInstanceSave(d, list.map((i) => i.instance_id));
    if ('error' in res) {
      instError = res.error;
      instErrorField = res.focus;
      instFocus = res.focus;
      rerenderInstances();
      return;
    }
    // The enabled toggle may have changed since the editor opened: keep the server's current state.
    res.args.enabled = list.find((i) => i.instance_id === res.args.instance_id)?.enabled ?? res.args.enabled;
    const savedId = res.args.instance_id || '';
    void runInstanceAction(res.args, () => {
      instDraft = null;
      instFocus = `ed:${savedId}`;
      showToast(t('instance.saved', { id: savedId }));
    });
  };
  return form;
}

function buildEnvEditor(d: InstanceDraft): HTMLFieldSetElement {
  const fs = mk('fieldset', 'seat-cfg-field');
  fs.style.border = '0';
  fs.style.margin = '0';
  fs.style.padding = '0';
  fs.appendChild(mk('legend', '', t('instance.env')));
  const hint = mk('div', 'seat-policy-note', t('instance.refHint'));
  hint.id = 'inst-ref-hint';
  fs.appendChild(hint);
  d.env.forEach((row, i) => {
    const line = mk('div', 'seat-cfg-top');
    const errAt = (focus: string) => Boolean(instError) && instErrorField === focus;
    const name = mk('input', 'cfg-select');
    name.type = 'text';
    name.value = row.name;
    name.autocomplete = 'off';
    name.spellcheck = false;
    name.dataset.ifocus = `envn:${i}`;
    name.setAttribute('aria-label', `${t('instance.envName')} ${i + 1}`);
    if (errAt(`envn:${i}`)) {
      name.setAttribute('aria-invalid', 'true');
      name.setAttribute('aria-describedby', 'inst-error');
    }
    const mode = mk('select', 'cfg-select');
    mode.setAttribute('aria-label', `${t('instance.envKind')} ${i + 1}`);
    const plain = mk('option', '', t('instance.envValue'));
    plain.value = 'value';
    const ref = mk('option', '', t('instance.envRef'));
    ref.value = 'ref';
    mode.append(plain, ref);
    const text = mk('input', 'cfg-select');
    text.type = 'text';
    text.value = row.text;
    text.autocomplete = 'off';
    text.spellcheck = false;
    text.dataset.ifocus = `env:${i}`;
    text.setAttribute('aria-label', `${t('instance.envValue')} ${i + 1}`);
    text.setAttribute('aria-describedby', errAt(`env:${i}`) ? 'inst-error inst-ref-hint' : 'inst-ref-hint');
    // A secret-looking name only takes a reference: the plain-value choice is disabled, the value is checked live.
    const sync = () => {
      const secret = isSecretName(row.name);
      if (secret) row.ref = true;
      plain.disabled = secret;
      mode.value = row.ref ? 'ref' : 'value';
      text.placeholder = row.ref ? REF_PLACEHOLDER : '';
      const wrong = (row.ref && row.text.trim() !== '' && !isSecretRef(row.text.trim())) || Boolean(row.redacted && !row.text.trim());
      text.setAttribute('aria-invalid', String(wrong || errAt(`env:${i}`)));
    };
    name.oninput = () => { row.name = name.value; sync(); };
    mode.onchange = () => { row.ref = mode.value === 'ref'; sync(); };
    text.oninput = () => { row.text = text.value; sync(); };
    sync();
    const rm = mk('button', 'icon-btn', '×');
    rm.setAttribute('aria-label', t('instance.envRemove', { name: row.name || String(i + 1) }));
    rm.onclick = () => {
      d.env.splice(i, 1);
      instFocus = 'envadd';
      rerenderInstances();
    };
    name.style.flex = '1 1 0';
    mode.style.flex = '0 0 auto';
    mode.style.width = 'auto';
    text.style.flex = '2 1 0';
    line.append(name, mode, text, rm);
    fs.appendChild(line);
  });
  const add = mk('button', 'btn btn-xs', t('instance.envAdd'));
  add.dataset.ifocus = 'envadd';
  add.disabled = d.env.length >= MAX_ENV_ROWS;
  add.style.alignSelf = 'flex-start';
  add.onclick = () => {
    d.env.push({ name: '', ref: false, text: '' });
    instFocus = `envn:${d.env.length - 1}`;
    rerenderInstances();
  };
  fs.appendChild(add);
  return fs;
}

function buildInstancesSection(): HTMLDetailsElement {
  const sec = instanceBox(mk('details', 'inst-section'));
  sec.id = 'provider-instances';
  sec.style.gridColumn = '1 / -1';
  sec.open = instOpen || Boolean(instDraft) || Boolean(instError);
  sec.addEventListener('toggle', () => {
    instOpen = sec.open;
  });
  const instances = catalogInstances();
  const list = instances || [];
  const summary = mk('summary', '', t('instance.section', { count: list.length }));
  summary.style.cursor = 'pointer';
  summary.style.fontWeight = '700';
  sec.appendChild(summary);
  const errEl = mk('div', instError ? 'seat-policy-warn' : '', instError);
  errEl.id = 'inst-error';
  errEl.setAttribute('role', 'alert');
  if (instances === null) {
    sec.append(errEl, mk('div', 'seat-policy-note', t('instance.loading')));
    return sec;
  }
  for (const drv of [...new Set(list.map((i) => i.driver))]) {
    const ul = mk('ul');
    ul.setAttribute('aria-label', driverLabel(drv));
    ul.style.listStyle = 'none';
    ul.style.margin = '0';
    ul.style.padding = '0';
    for (const inst of list) if (inst.driver === drv) ul.appendChild(buildInstanceRow(inst));
    sec.append(mk('span', 'provider-badge', driverLabel(drv)), ul);
  }
  if (instDraft) {
    sec.appendChild(buildInstanceEditor(instDraft, errEl));
  } else {
    sec.appendChild(errEl);
    const add = mk('button', 'btn btn-xs', t('instance.new'));
    add.dataset.ifocus = 'new';
    const firstDriver = catalogDrivers().find((x) => x.multi_instance);
    add.disabled = !firstDriver;
    add.onclick = () => {
      if (!firstDriver) return;
      instDraft = newInstanceDraft(firstDriver);
      instError = '';
      instFocus = 'id';
      rerenderInstances();
    };
    sec.appendChild(add);
  }
  return sec;
}

let panelRoom = '';
let expandedSeat = 0;

export function updateProviderPanel(): void {
  if (!ST.currentRoom) return;
  if (!S.showConfigPanel) {
    if (S.lastProviderKey !== 'hidden') {
      S.lastProviderKey = 'hidden';
      D.elProviderSlot.innerHTML = '';
    }
    return;
  }
  const room = ST.currentRoom;
  if (panelRoom !== room.room_id) {
    panelRoom = room.room_id;
    expandedSeat = 0;
  }
  const lockedSeats = room.seat_configs.map((c) => isSeatHandleLocked(c.handle));
  if (S.editingSeatHandle && isSeatHandleLocked(S.editingSeatHandle)) {
    S.editingSeatHandle = null;
  }
  const catModelsFp = ALL_PROVIDERS.map((p) => (ST.catalog?.providers?.[p]?.models?.length || 0)).join(',');
  const key = JSON.stringify({
    loc: getLocale(),
    roomId: room.room_id,
    design: roomDesign(room),
    title: room.title,
    access: room.default_access_mode,
    show: S.showConfigPanel,
    hasArchive: ST.workTotal > 0,
    seats: room.seat_configs,
    serialWriters: Boolean(room.serial_writers),
    mcpProfile: room.mcp_profile || 'lean',
    autoMode: room.auto_mode,
    autoCompact: room.auto_compact !== false,
    policies: ST.effectiveSeatPolicies,
    catLoaded: Boolean(ST.catalog),
    catRev: ST.catalog?.catalogRevision || '',
    catModelsFp,
    editing: S.editingSeatHandle || '',
    lockedSeats,
    instances: ST.catalog?.providerInstances || null,
    instError,
    instRev,
  });
  if (key === S.lastProviderKey) return;
  S.lastProviderKey = key;

  const defaultMode = (p: ProviderId) => (p === 'antigravity' ? 'turbo' : 'full-access');
  // Keep unsupported requests blocked. Only a separate access edit may widen them.
  const requestedMode = (p: ProviderId, want: string) =>
    want === 'turbo' || want === 'full-access' ? defaultMode(p) : want || 'read-only';

  // A catalog refresh after saving a strategy can otherwise drop keyboard focus from the reopened editor.
  instFocus ||= D.elProviderSlot.querySelector<HTMLElement>('[data-ifocus]:focus')?.dataset.ifocus || '';
  // Focusing a select again would defer the server's access-policy refresh until blur.
  const seatFocus = D.elProviderSlot.querySelector('.seat-cfg-card:focus-within .seat-expand')?.getAttribute('aria-controls');
  const scroll = D.elProviderSlot.scrollTop;
  D.elProviderSlot.innerHTML = '';

  const runtimeBar = mk('div', 'room-runtime-bar');

  const modeSeg = mk('div', 'seg');
  const group = room.auto_mode === 'group';
  modeSeg.title = t(group ? 'provider.groupExecution' : 'provider.roomModeTitle');
  modeSeg.setAttribute('role', 'group');
  modeSeg.setAttribute('aria-label', modeSeg.title);
  const isSerial = Boolean(room.serial_writers);
  for (const [serialVal, lbl] of [
    [false, t('provider.roomModeParallel')],
    [true, t(group ? 'provider.groupSerial' : 'provider.roomModeSerial')],
  ] as const) {
    const b = mk('button', isSerial === serialVal ? 'active' : '', lbl);
    b.setAttribute('aria-pressed', String(isSerial === serialVal));
    b.onclick = () => {
      const curRoom = ST.currentRoom;
      if (!curRoom || Boolean(curRoom.serial_writers) === serialVal) return;
      H.optimisticRoomPatch(curRoom.room_id, { serial_writers: serialVal });
      void H.dispatch({ action: 'update_room', room_id: curRoom.room_id, serial_writers: serialVal }).catch(H.handleActionError);
    };
    modeSeg.appendChild(b);
  }

  const mcpSeg = mk('div', 'seg');
  mcpSeg.title = t('provider.mcpTitle');
  mcpSeg.setAttribute('role', 'group');
  mcpSeg.setAttribute('aria-label', mcpSeg.title);
  const curMcp = room.mcp_profile === 'full' ? 'full' : 'lean';
  for (const [mcpVal, lbl] of [
    ['lean', t('provider.mcpLean')],
    ['full', t('provider.mcpFull')],
  ] as const) {
    const b = mk('button', curMcp === mcpVal ? 'active' : '', lbl);
    b.setAttribute('aria-pressed', String(curMcp === mcpVal));
    b.onclick = () => {
      const curRoom = ST.currentRoom;
      const activeMcp = curRoom?.mcp_profile === 'full' ? 'full' : 'lean';
      if (!curRoom || activeMcp === mcpVal) return;
      H.optimisticRoomPatch(curRoom.room_id, { mcp_profile: mcpVal });
      void H.dispatch({ action: 'update_room', room_id: curRoom.room_id, mcp_profile: mcpVal }).catch(H.handleActionError);
    };
    mcpSeg.appendChild(b);
  }

  runtimeBar.append(modeSeg, mcpSeg);
  if (room.auto_mode !== undefined) {
    const curAutoCompact = room.auto_compact !== false;
    const acBtn = mk('button', `effort-quick-sel${curAutoCompact ? ' auto-active' : ''}`,
      t(curAutoCompact ? 'provider.autoCompactOn' : 'provider.autoCompactOff'));
    acBtn.title = t('provider.autoCompactTitle');
    acBtn.setAttribute('aria-pressed', String(curAutoCompact));
    acBtn.onclick = () => {
      const curRoom = ST.currentRoom;
      if (!curRoom) return;
      const nextVal = !(curRoom.auto_compact !== false);
      H.optimisticRoomPatch(curRoom.room_id, { auto_compact: nextVal });
      void H.dispatch({ action: 'update_room', room_id: curRoom.room_id, auto_compact: nextVal }).catch(H.handleActionError);
    };
    runtimeBar.append(acBtn);
  }
  if (ST.workTotal > 0) runtimeBar.append(archiveButton(room.room_id));
  const pbar = mk('div', 'provider-bar');

  const claudeCat = ST.catalog?.providers?.claude;
  const claudeDefault = firstSelectable(claudeCat);
  const claudeBlocked = Boolean(claudeCat?.models?.length && !claudeDefault);
  const liveSeats = () => ST.currentRoom?.seat_configs || room.seat_configs;
  const seatAt = (handle: string, fallbackIdx: number) => {
    const seats = liveSeats();
    const byHandle = seats.findIndex((s) => s.handle === handle);
    return { seats, i: byHandle !== -1 ? byHandle : fallbackIdx };
  };

  room.seat_configs.forEach((cfg, idx) => {
    const provCat = ST.catalog?.providers?.[cfg.provider];
    const models = seatModels(cfg, provCat?.models || [], ST.catalog?.providerInstances || []);
    const isClaude = cfg.provider === 'claude';
    const requested = cfg.model || (isClaude ? 'opus' : '');
    const activeModel = isClaude ? models.find(m => m.id === requested) : findActiveModelEntry(cfg, models);
    const note = isClaude ? claudeModelNote(activeModel) : '';
    const effortModel = activeModel || models[0];
    const efforts = [...(effortModel?.efforts ?? provCat?.defaultEfforts ?? ['low', 'medium', 'high', 'xhigh', 'max'])];
    const noEffort = isClaude && (!activeModel || !efforts.length || activeModel.verification === 'incompatible');
    const staleEffort = activeModel?.verification === 'listed' && !efforts.includes(cfg.effort);
    const shownEffort = noEffort || staleEffort ? '—' : cfg.effort;
    const locked = lockedSeats[idx];

    const card = mk('div', `seat-cfg-card prov-${cfg.provider} ${cfg.enabled ? '' : 'disabled'}`);
    const top = mk('div', 'seat-cfg-top');

    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.checked = cfg.enabled;
    cb.setAttribute('aria-label', `@${cfg.handle} ${t('provider.active')}`);
    cb.onchange = () => {
      const { seats, i } = seatAt(cfg.handle, idx);
      void H.saveSeats(seats.map((s, j) => (j === i ? { ...s, enabled: cb.checked } : s)));
    };
    const identity = mk('div', 'seat-id');
    top.append(cb, avatar(cfg.provider), identity);

    const makeHandleBtn = (handleText: string, isLocked: boolean) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'seat-handle-btn';
      btn.textContent = `@${handleText}`;
      btn.disabled = isLocked;
      btn.title = isLocked ? t('provider.handleLockedTitle') : t('provider.renameHandleTitle');
      if (!isLocked) {
        btn.onclick = () => {
          S.editingSeatHandle = handleText;
          updateProviderPanel();
        };
      }
      return btn;
    };

    if (S.editingSeatHandle === cfg.handle && !locked) {
      const autoBase = deriveModelHandleBase(cfg.provider, cfg.model, {
        profile: cfg.profile,
        resolvedModel: activeModel?.resolvedModel,
      });
      const inp = document.createElement('input');
      inp.type = 'text';
      inp.className = 'seat-handle-input';
      inp.value = cfg.handle;
      inp.placeholder = autoBase;
      inp.setAttribute('aria-label', `@${cfg.handle}`);
      let finished = false;
      const commit = (cancel: boolean, fromBlur: boolean) => {
        if (finished) return;
        finished = true;
        S.editingSeatHandle = null;
        const restoreBtn = (h: string) => {
          const btn = makeHandleBtn(h, isSeatHandleLocked(h));
          if (inp.isConnected) inp.replaceWith(btn);
          if (!fromBlur) btn.focus();
          return btn;
        };
        const { seats, i } = seatAt(cfg.handle, idx);
        const curSeat = seats[i];
        if (cancel || !curSeat || isSeatHandleLocked(curSeat.handle)) {
          restoreBtn(curSeat?.handle || cfg.handle);
          return;
        }
        const otherLow = new Set(seats.filter((_, j) => j !== i).map((x) => x.handle.toLowerCase()));
        const raw = inp.value.trim();
        let nextHandle: string;
        let isCustom: boolean;
        if (!raw) {
          nextHandle = pickUniqueHandle(autoBase, otherLow);
          isCustom = false;
        } else {
          const norm = sanitizeHandleInput(raw);
          if (!norm || RESERVED_SEAT_HANDLES.has(norm)) {
            showToast(t('provider.handleInvalid'));
            restoreBtn(curSeat.handle);
            return;
          }
          if (otherLow.has(norm)) {
            showToast(t('provider.handleDuplicate', { handle: norm }));
            restoreBtn(curSeat.handle);
            return;
          }
          nextHandle = norm;
          isCustom = !matchesDerivedHandle(norm, autoBase);
        }
        if (nextHandle === curSeat.handle && Boolean(curSeat.custom_handle) === isCustom) {
          restoreBtn(curSeat.handle);
          return;
        }
        const nextSeats = seats.map((s, j) =>
          j === i
            ? {
                ...s,
                handle: nextHandle,
                label: isCustom
                  ? nextHandle
                  : (activeModel?.displayName || stripModelPath(s.model) || nextHandle).slice(0, 60),
                custom_handle: isCustom,
              }
            : s,
        );
        if (fromBlur) {
          // Swap only the input in-place so a simultaneous click on another card's control is never swallowed.
          restoreBtn(nextHandle);
          if (ST.currentRoom) {
            store.set({ currentRoom: { ...ST.currentRoom, seat_configs: nextSeats } });
            H.updateMentionBar();
            void H.dispatch({ action: 'update_seats', room_id: ST.currentRoom.room_id, seat_configs: nextSeats }).catch(
              H.handleActionError,
            );
          }
        } else {
          void H.saveSeats(nextSeats);
          queueMicrotask(() => {
            const liveCard = D.elProviderSlot.querySelectorAll('.seat-cfg-card')[i];
            (liveCard?.querySelector('.seat-handle-btn') as HTMLElement | null)?.focus();
          });
        }
      };
      inp.onkeydown = (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          commit(false, false);
        } else if (e.key === 'Escape') {
          e.preventDefault();
          commit(true, false);
        }
      };
      inp.onblur = () => commit(false, true);
      identity.appendChild(inp);
      queueMicrotask(() => {
        inp.focus();
        inp.select();
      });
    } else {
      identity.appendChild(makeHandleBtn(cfg.handle, locked));
    }

    identity.appendChild(mk('small', '', providerBadgeMeta(cfg.provider).short));
    const seatPol = ST.effectiveSeatPolicies[cfg.handle];
    const effective = cfg.enabled && seatPol?.enforceable && !seatPol.blocked &&
      seatPol.configured_access_mode === cfg.access_mode && seatPol.effective_access_mode;
    const mode = effective || requestedMode(cfg.provider, cfg.access_mode);
    const access = mk('span', seatPol?.blocked || (cfg.enabled && mode === defaultMode(cfg.provider)) ? 'warn' : '',
      seatPol?.blocked ? t('access.unavailable') : localizedAccessModeOption(cfg.provider, mode));
    access.appendChild(mk('small', '', seatPol?.blocked ? localizedAccessModeOption(cfg.provider, mode)
      : t(effective ? 'provider.effective' : 'provider.configured')));
    const expand = mk('button', 'seat-expand');
    const model = mk('span', '', activeModel?.displayName || requested || cfg.label);
    model.title = [model.textContent, note].filter(Boolean).join(' · ');
    if (note) model.appendChild(mk('small', '', note));
    expand.append(model, mk('span', '', shownEffort), access);
    expand.title = t('provider.details', { handle: cfg.handle });
    expand.setAttribute('aria-label', [expand.title, model.title, shownEffort, access.firstChild?.textContent,
      access.lastChild?.textContent].join(', '));
    expand.setAttribute('aria-expanded', String(expandedSeat === idx));
    const details = mk('div', 'seat-details');
    details.id = `seat-details-${idx}`;
    expand.setAttribute('aria-controls', details.id);
    expand.onclick = () => {
      expandedSeat = expandedSeat === idx ? -1 : idx;
      pbar.querySelectorAll('.seat-expand').forEach((b, i) => b.setAttribute('aria-expanded', String(i === expandedSeat)));
      expand.focus({ preventScroll: true });
      card.scrollIntoView({ block: 'nearest' });
    };
    top.appendChild(expand);
    const grid = mk('div', 'seat-cfg-grid');
    details.appendChild(grid);
    if (isClaude) {
      const version = activeModel?.cliVersion || models[0]?.cliVersion;
      const status = activeModel?.verification === 'listed' ? t('provider.modelListed') :
        [t('provider.name.claude'), version, note].filter(Boolean).join(' · ');
      details.appendChild(mk('small', '', activeModel?.verification === 'listed' && version ? `${status} ${version}` : status));
    }
    if (locked) details.appendChild(mk('small', '', t('provider.handleLockedTitle')));

    if (room.seat_configs.length > 1) {
      const rem = mk('button', 'icon-btn', t('provider.removeSeat'));
      rem.disabled = locked;
      rem.title = locked ? t('provider.handleLockedTitle') : t('provider.removeSeat');
      rem.setAttribute('aria-label', rem.title);
      if (!locked) {
        rem.onclick = () => {
          const { seats, i } = seatAt(cfg.handle, idx);
          if (seats.length <= 1 || isSeatHandleLocked(seats[i]?.handle || cfg.handle)) return;
          expandedSeat = -1;
          void H.saveSeats(seats.filter((_, j) => j !== i));
        };
      }
      details.appendChild(rem);
    }
    card.append(top, details);

    const autoIdentity = (
      curSeat: SeatConfig,
      otherLow: Set<string>,
      p: ProviderId,
      model: string,
      profile: string,
      entry?: ModelEntry,
    ) => {
      if (isSeatHandleLocked(curSeat.handle) || !isAutoDerivedHandle(curSeat, activeModel)) {
        return { handle: curSeat.handle, label: curSeat.label, custom_handle: curSeat.custom_handle };
      }
      const handle = pickUniqueHandle(
        deriveModelHandleBase(p, model, { profile, resolvedModel: entry?.resolvedModel }),
        otherLow,
      );
      return {
        handle,
        label: (entry?.displayName || stripModelPath(model) || handle).slice(0, 60),
        custom_handle: false,
      };
    };

    function seatSelect(label: string, group?: string): HTMLSelectElement {
      const field = mk('div', 'seat-cfg-field');
      const caption = mk('span', '', group ? `${label} · ${group}` : label);
      caption.title = caption.textContent || '';
      const select = mk('select', 'cfg-select');
      select.setAttribute('aria-label', `@${cfg.handle} ${label}`);
      field.append(caption, select);
      grid.appendChild(field);
      return select;
    }

    // Provider (CLI / Harness)
    const provSel = seatSelect(t('provider.labelProvider'));
    provSel.disabled = locked;
    for (const pKey of ALL_PROVIDERS) {
      const opt = document.createElement('option');
      opt.value = pKey;
      opt.disabled = pKey === 'claude' && claudeBlocked;
      opt.textContent = localizedProviderLabel(pKey, ST.catalog?.providers?.[pKey]?.label || pKey);
      if (cfg.provider === pKey) {
        opt.selected = true;
        provSel.title = locked ? t('provider.handleLockedTitle') : opt.textContent;
      }
      provSel.appendChild(opt);
    }
    provSel.onchange = () => {
      const { seats, i } = seatAt(cfg.handle, idx);
      const curSeat = seats[i];
      if (!curSeat || isSeatHandleLocked(curSeat.handle)) return;
      const otherLow = new Set(seats.filter((_, j) => j !== i).map((x) => x.handle.toLowerCase()));
      const newProv = provSel.value as ProviderId;
      const newProvCat = ST.catalog?.providers?.[newProv];
      if (newProv === 'claude' && claudeBlocked) return;
      const firstModel = newProv === 'claude' ? claudeDefault : newProvCat?.models?.[0];
      const nextModel = firstModel?.id || '';
      const nextProfile = newProv === 'hermes' ? firstModel?.profile || 'default' : '';
      const nextHermesProv = newProv === 'hermes' ? firstModel?.hermesProvider || '' : '';
      const idPatch = autoIdentity(curSeat, otherLow, newProv, nextModel, nextProfile, firstModel);
      void H.saveSeats(
        seats.map((s, j) =>
          j === i
            ? {
                ...s,
                ...idPatch,
                provider: newProv,
                instance: newProv,
                model: nextModel,
                effort: modelEffort(firstModel, newProvCat, 'high'),
                access_mode: requestedMode(newProv, s.access_mode),
                profile: nextProfile,
                hermes_provider: nextHermesProv,
              }
            : s,
        ),
      );
    };

    // Model (compact grouped dropdown when provider reports groups, e.g. Hermes / OpenCode)
    const isHermes = cfg.provider === 'hermes';
    const activeGrp =
      activeModel?.groupKind === 'profile'
        ? cfg.profile || 'default'
        : activeModel?.group || (isHermes ? cfg.hermes_provider || '' : '');
    const modSel = seatSelect(t('provider.labelModel'), activeGrp);
    modSel.disabled = locked;
    const entryByVal = new Map<string, ModelEntry>();
    if (isHermes && models.length === 0) {
      const defEntry: ModelEntry = {
        id: '',
        profile: cfg.profile || 'default',
        hermesProvider: '',
        displayName: t('provider.hermesProfileDefault', { profile: cfg.profile || 'default' }),
      };
      const defKey = hermesModelKey(defEntry);
      entryByVal.set(defKey, defEntry);
      const defOpt = document.createElement('option');
      defOpt.value = defKey;
      defOpt.textContent = defEntry.displayName!;
      if (!cfg.model) defOpt.selected = true;
      modSel.appendChild(defOpt);
    }
    const hasGroups = models.some((m) => Boolean(m.group));
    const groupEls = new Map<string, HTMLOptGroupElement>();
    let foundModel = false;
    for (const m of models) {
      const optVal = isHermes ? hermesModelKey(m) : m.id;
      entryByVal.set(optVal, m);
      const opt = document.createElement('option');
      opt.value = optVal;
      if (isClaude) opt.title = m.id;
      opt.disabled = m.verification === 'incompatible';
      opt.textContent = [m.displayName || stripModelPath(m.id), isClaude && claudeModelNote(m)].filter(Boolean).join(' · ');
      if (activeModel === m) {
        opt.selected = true;
        foundModel = true;
      }
      if (hasGroups && m.group) {
        const gLabel = m.groupKind === 'profile' ? t('provider.hermesGroupProfiles') : m.group;
        let grpEl = groupEls.get(gLabel);
        if (!grpEl) {
          grpEl = document.createElement('optgroup');
          grpEl.label = gLabel;
          groupEls.set(gLabel, grpEl);
          modSel.appendChild(grpEl);
        }
        grpEl.appendChild(opt);
      } else {
        modSel.appendChild(opt);
      }
    }
    if (!foundModel && (requested || (isHermes && cfg.profile && cfg.profile !== 'default'))) {
      const curOpt = document.createElement('option');
      curOpt.value = isHermes
        ? hermesModelKey({ profile: cfg.profile || 'default', hermesProvider: cfg.hermes_provider || '', id: cfg.model })
        : requested;
      curOpt.textContent = requested ? [stripModelPath(requested), note].filter(Boolean).join(' · ')
        : t('provider.hermesProfileDefault', { profile: cfg.profile });
      curOpt.selected = true;
      modSel.appendChild(curOpt);
    }
    const activeDisp = activeModel?.displayName || stripModelPath(cfg.model) || cfg.profile || '';
    modSel.title = locked
      ? t('provider.handleLockedTitle')
      : activeGrp && activeDisp
        ? `${activeGrp} / ${activeDisp}`
        : isClaude ? model.title : activeDisp;
    modSel.onchange = () => {
      const { seats, i } = seatAt(cfg.handle, idx);
      const curSeat = seats[i];
      if (!curSeat || isSeatHandleLocked(curSeat.handle)) return;
      const otherLow = new Set(seats.filter((_, j) => j !== i).map((x) => x.handle.toLowerCase()));
      const chosen = entryByVal.get(modSel.value);
      if (chosen?.verification === 'incompatible') return;
      const nextModel = chosen ? chosen.id : isHermes ? curSeat.model : modSel.value;
      const nextProfile = isHermes ? chosen?.profile || 'default' : chosen?.profile || curSeat.profile;
      const nextHermesProv = isHermes ? chosen?.hermesProvider || '' : '';
      const idPatch = autoIdentity(curSeat, otherLow, curSeat.provider, nextModel, nextProfile, chosen);
      void H.saveSeats(
        seats.map((s, j) =>
          j === i
            ? {
                ...s,
                ...idPatch,
                model: nextModel,
                effort: modelEffort(chosen, provCat, s.effort, s.effort),
                profile: nextProfile,
                hermes_provider: nextHermesProv,
              }
            : s,
        ),
      );
    };

    // Thinking
    if (cfg.effort && !staleEffort && !efforts.includes(cfg.effort)) efforts.push(cfg.effort);
    const effSel = seatSelect(t('provider.labelThinking'));
    effSel.disabled = noEffort;
    if (noEffort || staleEffort) {
      const missing = new Option('—', '', true, true);
      missing.disabled = true;
      effSel.add(missing);
    }
    for (const e of noEffort ? [] : efforts) {
      const opt = document.createElement('option');
      opt.value = e;
      opt.textContent = e;
      if (e === cfg.effort) opt.selected = true;
      effSel.appendChild(opt);
    }
    effSel.onchange = () => {
      if (!effSel.value) return;
      const { seats, i } = seatAt(cfg.handle, idx);
      void H.saveSeats(seats.map((s, j) => (j === i ? { ...s, effort: effSel.value } : s)));
    };

    // Access
    const accSel = seatSelect(t('provider.labelAccess'));
    const accChoices = [...(provCat?.accessModes || [
      { id: 'read-only', label: localizedAccessModeOption(cfg.provider, 'read-only') },
      { id: 'workspace-edit', label: localizedAccessModeOption(cfg.provider, 'workspace-edit') },
      {
        id: cfg.provider === 'antigravity' ? 'turbo' : 'full-access',
        label: localizedAccessModeOption(cfg.provider, cfg.provider === 'antigravity' ? 'turbo' : 'full-access'),
      },
    ])];
    const selectedMode = requestedMode(cfg.provider, cfg.access_mode);
    if (!accChoices.some((a) => a.id === selectedMode)) {
      accChoices.unshift({ id: selectedMode, label: localizedAccessModeOption(cfg.provider, selectedMode), blocked: true });
    }
    for (const a of accChoices) {
      const opt = document.createElement('option');
      opt.value = a.id;
      let label = localizedAccessModeOption(cfg.provider, a.id, a.label);
      const unavailText = t('access.unavailable');
      if (
        (a as any).blocked &&
        !label.toLowerCase().includes(unavailText.toLowerCase()) &&
        !/不支援|不可用|unavailable|nicht verfügbar/i.test(label)
      ) {
        label = `${label} (${unavailText})`;
      }
      opt.textContent = label;
      opt.selected = a.id === selectedMode;
      accSel.appendChild(opt);
    }
    const changeAccess = async (next: string) => {
      accSel.value = selectedMode;
      if (next === selectedMode) return;
      if (next !== 'read-only' && !(next === 'workspace-edit' && selectedMode === defaultMode(cfg.provider))) {
        const label = localizedAccessModeOption(cfg.provider, next);
        const ok = await confirmDialog({
          title: t('provider.raise'),
          scope: `@${cfg.handle}`,
          body: `${localizedAccessModeOption(cfg.provider, selectedMode)} → ${label}`,
          confirmLabel: t('policy.switchModeBtn', { mode: label }),
          danger: true,
        });
        if (!ok || ST.currentRoom?.room_id !== room.room_id ||
            JSON.stringify(ST.currentRoom.seat_configs[idx]) !== JSON.stringify(cfg)) return;
      }
      const { seats, i } = seatAt(cfg.handle, idx);
      void H.saveSeats(seats.map((s, j) => (j === i ? { ...s, access_mode: next } : s)));
    };
    accSel.onchange = () => void changeAccess(accSel.value);

    const instField = buildSeatInstanceField(cfg, Boolean(locked), (instanceId) => {
      const { seats, i } = seatAt(cfg.handle, idx);
      if (isSeatHandleLocked(seats[i]?.handle || cfg.handle)) return;
      void H.saveSeats(seats.map((s, j) => (j === i ? { ...s, instance: instanceId } : s)));
    });
    if (instField) grid.appendChild(instField);
    if (seatPol && seatPol.blocked) {
      // Leave room for the selected mode and its localized availability warning.
      accSel.parentElement!.style.gridColumn = '1 / -1';
      const warn = document.createElement('div');
      warn.className = 'seat-policy-warn';
      const msg = document.createElement('span');
      msg.textContent = t('policy.blockedHint', {
        reason: seatPol.reason || t('access.unavailable'),
      });
      warn.appendChild(msg);
      const canModeSwitch = !cfg.plan_mode && !seatPol.access_mode_locked;
      const fix = canModeSwitch
        ? accChoices.find((a) => a.id === defaultMode(cfg.provider) && !(a as any).blocked) ||
          accChoices.find((a) => !(a as any).blocked)
        : undefined;
      if (
        fix &&
        fix.id !== cfg.access_mode &&
        !(fix.id === 'turbo' && cfg.access_mode === 'full-access') &&
        !(fix.id === 'full-access' && cfg.access_mode === 'turbo')
      ) {
        const fixBtn = document.createElement('button');
        fixBtn.type = 'button';
        fixBtn.className = 'btn btn-xs';
        fixBtn.textContent = t('policy.switchModeBtn', {
          mode: localizedAccessModeOption(cfg.provider, fix.id, fix.label),
        });
        fixBtn.onclick = () => void changeAccess(fix.id);
        warn.appendChild(fixBtn);
      }
      card.appendChild(warn);
    } else if (seatPol && seatPol.reason) {
      const note = document.createElement('div');
      note.className = 'seat-policy-note';
      note.textContent = seatPol.reason;
      card.appendChild(note);
    }
    pbar.appendChild(card);
  });

  const addTile = mk('div', 'add-seat-tile');
  const addBtn = mk('button', 'btn btn-primary', t('provider.addModel'));
  addBtn.onclick = () => {
    const seats = liveSeats();
    const existingHandles = new Set(seats.map((s) => s.handle.toLowerCase()));
    const usedAgyModels = new Set(seats.filter((s) => s.provider === 'antigravity').map((s) => s.model));
    const hasClaude = seats.some((s) => s.provider === 'claude');
    const isClaude = !hasClaude && !claudeBlocked && Boolean(claudeCat?.available);
    const addProv: ProviderId = isClaude ? 'claude' : 'antigravity';
    const agyModels = ST.catalog?.providers?.antigravity?.models || [];
    const pickedAgy =
      agyModels.find((m) => !usedAgyModels.has(m.id)) ||
      agyModels.find((m) => m.id.includes('claude')) ||
      agyModels[0];
    const pickedEntry = isClaude ? claudeDefault : pickedAgy;
    const addModel = isClaude ? pickedEntry?.id || 'opus' : pickedAgy?.id || 'gemini-4-carbon';
    const handle = pickUniqueHandle(
      deriveModelHandleBase(addProv, addModel, { resolvedModel: pickedEntry?.resolvedModel }),
      existingHandles,
    );
    const next: SeatConfig[] = [
      ...seats,
      {
        handle,
        label: (pickedEntry?.displayName || stripModelPath(addModel) || handle).slice(0, 60),
        provider: addProv,
        model: addModel,
        effort: modelEffort(pickedEntry, ST.catalog?.providers?.[addProv], 'medium'),
        access_mode: requestedMode(addProv, (ST.currentRoom || room).default_access_mode || 'read-only'),
        profile: '',
        // Review inherited access and model selection before joining a live room.
        enabled: false,
      },
    ];
    expandedSeat = seats.length;
    void H.saveSeats(next).then(() => {
      if (panelRoom !== room.room_id) return;
      const added = D.elProviderSlot.querySelector('.seat-cfg-card:last-child');
      added?.querySelector<HTMLElement>('.seat-expand')?.focus();
      added?.scrollIntoView({ block: 'nearest' });
    });
  };
  const refreshCatBtn = mk('button', 'btn', t('provider.reloadCatalog'));
  refreshCatBtn.onclick = () => {
    void H.fetchCatalog(true); // also refreshes the provider instances and their model listings
  };
  addTile.append(mk('h1', '', t('provider.labelProvider')), addBtn, refreshCatBtn);
  const page = mk('div', 'provider-page');
  const heading = mk('div', 'seat-heading');
  const bulk = mk('div');
  bulk.id = 'bulk-access';
  bulk.append(accessControls());
  heading.append(mk('h2', '', room.title), mk('small', '', t('provider.activeCount', {
    n: room.seat_configs.filter((c) => c.enabled).length,
    total: room.seat_configs.length,
  })), bulk);
  const labels = mk('div', 'seat-labels');
  labels.append(mk('span', '', t('provider.active')), mk('span', '', t('provider.seat')),
    mk('span', '', t('provider.labelModel')), mk('span', '', t('provider.labelThinking')),
    mk('span', '', t('provider.labelAccess')));
  const instances = buildInstancesSection();
  const settings = mk('h2', '', t('provider.settings'));
  const designs = mk('div', 'design-picker');
  designs.setAttribute('role', 'group');
  designs.setAttribute('aria-label', t('design.title'));
  designs.append(mk('strong', '', t('design.title')));
  for (const [design, label] of [
    ['matte', t('design.matte')], ['metal', t('design.metal')],
  ] as const) {
    const button = mk('button', 'btn', label);
    button.dataset.ifocus = 'design-' + design;
    button.setAttribute('aria-pressed', String(roomDesign(room) === design));
    button.onclick = () => {
      const current = ST.currentRoom;
      if (!current || current.room_id !== room.room_id || roomDesign(current) === design) return;
      if (current.design === undefined) {
        roomDesign(current, design);
        H.updateHeader();
        H.updateProviderPanel();
        return;
      }
      H.optimisticRoomPatch(current.room_id, { design });
      void H.dispatch({ action: 'update_room', room_id: current.room_id, design }).catch(H.handleActionError);
    };
    designs.append(button);
  }
  const nav = mk('nav', 'seat-nav');
  for (const [label, target] of [
    [t('provider.roomSeats'), heading],
    [t('provider.instances'), instances.querySelector('summary')!],
    [t('provider.settings'), settings],
  ] as const) {
    const jump = mk('button', '', label);
    if (target !== instances.firstChild) target.tabIndex = -1;
    jump.onclick = () => {
      if (target === instances.firstChild) instances.open = true;
      target.focus();
      target.scrollIntoView({ block: 'start' });
    };
    nav.appendChild(jump);
  }
  page.append(addTile, nav, heading, labels, pbar, settings, designs, runtimeBar, instances);
  D.elProviderSlot.appendChild(page);
  D.elProviderSlot.scrollTop = scroll;
  if (seatFocus) page.querySelector<HTMLElement>(`[aria-controls="${seatFocus}"]`)?.focus({ preventScroll: true });
  if (instFocus) {
    const target = D.elProviderSlot.querySelector<HTMLElement>(`[data-ifocus="${instFocus}"]`);
    instFocus = '';
    target?.focus();
  }
}

