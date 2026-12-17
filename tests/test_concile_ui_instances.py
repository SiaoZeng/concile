"""Provider-instance UI (plan tasks 3I / 3K): instance list, secret references, seat instance choice, dispatch schema.

Layers (same harness as `test_concile_ui_ux_comprehensive.py` / `test_concile_ui_e2e.py`):
1. Node/esbuild unit tests of the pure helpers in `ui/src/provider_panel.ts` (secret-name refusal, payloads,
   seat choices, forms built from the server's driver schemas `drivers.driver_catalog()`, reason codes,
   withheld secret-looking values) whose `instance_action` payloads are then checked against the
   `concile_app_dispatch` input schema (`additionalProperties: false`) and the server's own pre-write validation.
2. Real headless Chromium against an isolated `ConcileServer` serving the built bundle: list rendering from the
   catalog (status, localized reason, no secret value in the DOM), client-side refusal of plain secret values,
   create / enable / delete, keyboard close, editing a disabled instance, a legacy secret-looking literal that
   must be replaced by a reference, the openai_http form rendered from its schema (bool / int / help texts) with
   its model-listing failure, and the seat instance select (unavailable instances disabled).

NEVER touches `~/.concile`: everything runs in `tmp_path` on an ephemeral loopback port.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

from concile.mcp_protocol import TOOLS
from concile.providers.drivers import driver_catalog
from concile.dispatch_models import parse_request
from test_concile_ui_e2e import NODE_BIN, _find_playwright_module_path, _start_isolated_http_server
from test_concile_ui_ux_comprehensive import _run_node_esm

SECRET_SENTINEL = "S3CR3T-SENTINEL-3I-do-not-render"
PLAIN_SECRET = "sk-plain-secret-3I"
# A literal stored before 3K that egress redaction would alter: never shown, never saved back redacted.
LEGACY_SECRET = "sk-legacy-0123456789abcdefABCDEF0123"

_HELPERS_SCRIPT = r"""
import esbuild from 'esbuild';
import assert from 'node:assert/strict';

const built = await esbuild.build({
  stdin: {
    contents: `
      export * from './src/provider_panel';
      export { AUTO_ROUND_CHOICES, clampMaxRounds } from './src/composer';
      export { setLocale, t } from './src/i18n';
    `,
    resolveDir: process.cwd(),
    loader: 'ts',
  },
  bundle: true,
  format: 'esm',
  platform: 'node',
  write: false,
  logLevel: 'silent',
});
const ui = await import('data:text/javascript;base64,' + Buffer.from(built.outputFiles[0].text).toString('base64'));
ui.setLocale('en', false);
// The server's driver schemas (`concile.providers.drivers.driver_catalog()`), as the catalog delivers them.
const DRIVERS = __DRIVERS__;
const form = (driver) => ui.driverForm(driver, DRIVERS);

// Invalid values must never remove a safety cap through JavaScript coercion.
assert.deepEqual(ui.AUTO_ROUND_CHOICES, [0, 3, 6, 12, 30, 60, 120]);
for (const x of [null, undefined, true, false, '', ' ', ' 0', '0 ', '0.0', '0x0', '0e0', '0_0', [], [0], {}, 0.1, -0.9, NaN, Infinity]) {
  assert.equal(ui.clampMaxRounds(x), 12, String(x));
}
for (const [x, expected] of [[0, 0], ['0', 0], [-5, 1], ['-1', 1], ['+30', 30], [6, 6], [20, 20], [121, 120]]) {
  assert.equal(ui.clampMaxRounds(x), expected, String(x));
}

// Secret-like names mirror concile/providers/env.py SECRET_NAME_RE.
for (const n of ['API_KEY', 'OPENAI_API_KEY', 'GH_TOKEN', 'client_secret', 'DB_PASSWORD', 'PASSWD', 'AWS_CREDENTIALS']) {
  assert.ok(ui.isSecretName(n), n);
}
for (const n of ['PATH', 'PI_MODEL', 'HOME', 'LANG']) assert.ok(!ui.isSecretName(n), n);
for (const r of ['env:OPENAI_API_KEY', 'keychain:svc:acct', 'keychain:my service:me@host']) assert.ok(ui.isSecretRef(r), r);
for (const r of ['sk-123', 'env:', 'env:1BAD', 'keychain:svc', 'keychain::acct', 'file:/x']) assert.ok(!ui.isSecretRef(r), r);

const payloads = [];
const ok = (res) => {
  assert.ok(!('error' in res), JSON.stringify(res));
  payloads.push({ action: 'instance_action', ...res.args, client_request_id: 'req-3i' });
  return res.args;
};
const err = (res, focus) => {
  assert.ok('error' in res, JSON.stringify(res));
  assert.equal(res.focus, focus);
  return res.error;
};

// Pi instance: a secret-looking name refuses a plain value, even with the plain-value mode selected.
const PLAIN = '__PLAIN__';  // stand-in for a pasted secret value
const pi = ui.newInstanceDraft(form('pi'));
pi.instance_id = 'pi-work';
pi.label = 'Pi work';
pi.env = [{ name: 'OPENAI_API_KEY', ref: false, text: '__PLAIN__' }, { name: 'PI_MODEL', ref: false, text: 'local' }];
const msg = err(ui.buildInstanceSave(pi, []), 'env:0');
assert.ok(msg.includes('OPENAI_API_KEY'), msg);
assert.ok(!msg.includes('__PLAIN__'), 'an error message must never echo a value');
pi.env[0] = { name: 'OPENAI_API_KEY', ref: true, text: 'env:OPENAI_API_KEY' };
let args = ok(ui.buildInstanceSave(pi, ['codex']));
assert.deepEqual(args.env, [{ name: 'OPENAI_API_KEY', ref: 'env:OPENAI_API_KEY' }, { name: 'PI_MODEL', value: 'local' }]);
assert.deepEqual(args.config, {});
assert.equal(args.enabled, true);
// A non-secret name may still use a reference; a malformed one is refused.
pi.env = [{ name: 'PI_HOME', ref: true, text: 'not-a-ref' }];
err(ui.buildInstanceSave(pi, []), 'env:0');
pi.env = [{ name: 'PI_HOME', ref: true, text: 'keychain:pi:home' }];
ok(ui.buildInstanceSave(pi, []));
// Names: syntax, internal CONCILE_*, duplicates; ids: syntax and uniqueness on create.
pi.env = [{ name: '1BAD', ref: false, text: 'x' }];
err(ui.buildInstanceSave(pi, []), 'envn:0');
pi.env = [{ name: 'concile_child_seat', ref: false, text: '1' }];
err(ui.buildInstanceSave(pi, []), 'envn:0');
pi.env = [{ name: 'A', ref: false, text: '1' }, { name: 'A', ref: false, text: '2' }];
err(ui.buildInstanceSave(pi, []), 'envn:1');
pi.env = [{ name: '', ref: false, text: '' }];
assert.deepEqual(ok(ui.buildInstanceSave(pi, [])).env, [], 'empty rows are ignored');
pi.instance_id = 'Bad Id';
err(ui.buildInstanceSave(pi, []), 'id');
pi.instance_id = 'pi-work';
err(ui.buildInstanceSave(pi, ['pi-work']), 'id');

// ACP instance: flavor / command / args (one per line).
const acp = ui.newInstanceDraft(form('acp'));
assert.equal(acp.fields.flavor, 'generic', 'schema default');
assert.deepEqual(form('acp').fields.find((f) => f.name === 'flavor').enum, ['generic', 'opencode', 'agy', 'hermes']);
acp.instance_id = 'acp-gemini';
acp.fields = { flavor: 'generic', command: '/usr/local/bin/gemini', args: '--experimental-acp\n\n--yolo ' };
args = ok(ui.buildInstanceSave(acp, []));
assert.deepEqual(args.config, { flavor: 'generic', command: '/usr/local/bin/gemini', args: ['--experimental-acp', '--yolo'] });

// openai_http (task 3H): base_url required, api_key_ref only as reference, credential-like headers refused.
const KEY_REF = 'keychain:llm:local';  // a reference, never a key
const oh = ui.newInstanceDraft(form('openai_http'));
assert.deepEqual(form('openai_http').fields.map((f) => [f.name, f.kind]), [
  ['base_url', 'url'], ['api_key_ref', 'ref'], ['default_model', 'text'], ['headers', 'headers'],
  ['allow_insecure_http', 'bool'], ['connect_timeout_s', 'int'], ['retry', 'lines']]);
assert.deepEqual([oh.fields.allow_insecure_http, oh.fields.connect_timeout_s], ['false', '10'], 'schema defaults');
assert.equal(ui.fieldLabel(form('openai_http').fields[1]), 'API key (reference)');
oh.instance_id = 'local-llm';
err(ui.buildInstanceSave(oh, []), 'f:base_url');
oh.fields = { base_url: 'ftp://x' };
err(ui.buildInstanceSave(oh, []), 'f:base_url');
oh.fields = { base_url: 'http://127.0.0.1:8013/v1' };
oh.fields.api_key_ref = PLAIN;
assert.ok(!err(ui.buildInstanceSave(oh, []), 'f:api_key_ref').includes('__PLAIN__'));
oh.fields = { base_url: 'http://127.0.0.1:8013/v1', api_key_ref: KEY_REF, headers: `Authorization: Bearer ${PLAIN}` };
assert.ok(!err(ui.buildInstanceSave(oh, []), 'f:headers').includes('__PLAIN__'));
oh.fields = { base_url: 'http://127.0.0.1:8013/v1', api_key_ref: KEY_REF, headers: 'X-Api-Key: env:LLM_KEY' };
err(ui.buildInstanceSave(oh, []), 'f:headers');  // credential-like header names are refused, even as references
oh.fields = { base_url: 'http://127.0.0.1:8013/v1', api_key_ref: KEY_REF, default_model: 'ornith',
              headers: 'X-Org: acme', allow_insecure_http: 'false', connect_timeout_s: 'abc' };
err(ui.buildInstanceSave(oh, []), 'f:connect_timeout_s');
oh.fields.connect_timeout_s = '15';
args = ok(ui.buildInstanceSave(oh, []));
assert.deepEqual(args.config, { base_url: 'http://127.0.0.1:8013/v1', api_key_ref: KEY_REF, default_model: 'ornith',
                                headers: { 'X-Org': 'acme' }, allow_insecure_http: false, connect_timeout_s: 15 });
assert.equal(args.env, undefined, 'openai_http takes no env overlay');
oh.fields.allow_insecure_http = 'true';
oh.fields.connect_timeout_s = '';
args = ok(ui.buildInstanceSave(oh, []));
assert.equal(args.config.allow_insecure_http, true);
assert.ok(!('connect_timeout_s' in args.config), 'an empty optional field is left to the server default');
assert.ok(!('retry' in args.config), 'no retry override: the driver default applies');
// The generic per-instance retry override (plan 5D): one `key=value` per line, validated by the server.
oh.fields.retry = 'max_attempts=5\n\nmax_delay_s=120 ';
assert.deepEqual(ok(ui.buildInstanceSave(oh, [])).config.retry, ['max_attempts=5', 'max_delay_s=120']);
// Editing a stored instance shows every schema field with its stored value.
const ohStored = ui.draftFromInstance({ instance_id: 'local-llm', driver: 'openai_http', label: 'L', enabled: false,
  default: false, available: false, reason_code: 'disabled',
  config: { base_url: 'http://127.0.0.1:8013/v1', api_key_ref: KEY_REF, default_model: '', headers: { 'X-Org': 'a' },
            allow_insecure_http: false, connect_timeout_s: 10 } }, form('openai_http'));
assert.deepEqual(ohStored.fields, { base_url: 'http://127.0.0.1:8013/v1', api_key_ref: KEY_REF, default_model: '',
  headers: 'X-Org: a', allow_insecure_http: 'false', connect_timeout_s: '10', retry: '' });

// Built-in instances expose only the context policy besides label and enabled.
const codex = { instance_id: 'codex', driver: 'codex', label: 'ChatGPT / Codex', enabled: true, default: true, available: true, config: {}, env: [] };
const dd = ui.draftFromInstance(codex, form('codex'));
dd.label = 'Codex (work)';
args = ok(ui.buildInstanceSave(dd, ['codex']));
assert.deepEqual(args.config, { compaction_strategy: 'hybrid' });
dd.fields.compaction_strategy = 'provider_managed';
dd.fields.retry = 'max_attempts=4';
dd.env = [{ name: 'PI_MODEL', ref: false, text: 'example' }];
args = ok(ui.buildInstanceSave(dd, ['codex']));
assert.deepEqual(args.config, { compaction_strategy: 'provider_managed' });
assert.equal(args.env, undefined);
const edited = ui.draftFromInstance({ ...codex, config: args.config }, form('codex'));
assert.equal(edited.fields.compaction_strategy, 'provider_managed');
assert.deepEqual(ok(ui.buildInstanceSave(edited, ['codex'])).config, args.config);
const profiles = { '*': { window_tokens: 1000000, compact_percent: 80, active_tokens: 300000 },
  'model-a': { active_tokens: 0 }, 'model-b': { window_tokens: 272000, compact_percent: 100 } };
const withProfiles = ui.draftFromInstance({ ...codex, config: { context_profiles: profiles, retry: 'test' } }, form('codex'));
assert.deepEqual(ok(ui.buildInstanceSave(withProfiles, [])).config,
                 { compaction_strategy: 'hybrid', context_profiles: profiles });
const agy = ui.draftFromInstance({ ...codex, driver: 'antigravity', instance_id: 'antigravity',
  config: { context_profiles: profiles } }, form('antigravity'));
assert.deepEqual(ok(ui.buildInstanceSave(agy, [])).config,
                 { compaction_strategy: 'concile_managed', context_profiles: profiles });
for (const [key, value] of [['active_tokens', '-1'], ['window_tokens', '0'], ['window_tokens', '2147483648'],
                           ['compact_percent', '0'], ['compact_percent', '101'], ['compact_percent', '0.5'],
                           ['active_tokens', '1e5']]) {
  edited.context = [{ model: '*', [key]: value }];
  err(ui.buildInstanceSave(edited, []), 'ctx:0:' + key);
}
for (const model of ['', '*', '__proto__', 'prototype', 'constructor', 'two words', 'a'.repeat(257), 'same']) {
  edited.context = [{ model: '*' }, { model: 'same', compact_percent: '10' }, { model, window_tokens: '99' }];
  err(ui.buildInstanceSave(edited, []), 'ctx:2:model');
}
edited.context = Array.from({ length: 65 }, (_, i) => ({ model: String(i), compact_percent: '1' }));
err(ui.buildInstanceSave(edited, []), 'ctx:64:model');
withProfiles.context = [{ model: '*', window_tokens: '' }, { model: 'model-a' }];
assert.deepEqual(ok(ui.buildInstanceSave(withProfiles, [])).config, { compaction_strategy: 'hybrid' });
const locked = ui.draftFromInstance({ ...codex, instance_id: 'pi', driver: 'pi' }, form('pi'));
assert.deepEqual(Object.keys(ok(ui.buildInstanceSave(locked, ['pi']))).sort(),
                 ['driver', 'enabled', 'instance_id', 'label', 'subaction']);
// Editing a stored custom instance keeps config keys the form does not know and shows refs, never values.
const stored = { instance_id: 'pi-work', driver: 'pi', label: 'Pi', enabled: true, default: false, available: true,
                 config: { extra: 1 }, env: [{ name: 'OPENAI_API_KEY', ref: 'env:K' }, { name: 'PI_MODEL', value: 'm' }] };
const sd = ui.draftFromInstance(stored, form('pi'));
assert.deepEqual(sd.env, [{ name: 'OPENAI_API_KEY', ref: true, text: 'env:K' }, { name: 'PI_MODEL', ref: false, text: 'm' }]);
const kept = ui.buildInstanceSave(sd, ['pi-work']);  // not sent to the server: `extra` is a stand-in key
assert.deepEqual(kept.args.config, { extra: 1 });
// A legacy stored value that looks like a secret is withheld (`redacted`): saving needs a reference or removal.
const legacy = ui.draftFromInstance({ instance_id: 'pi-legacy', driver: 'pi', label: 'Legacy', enabled: true,
  default: false, available: false, reason_code: 'secret_literal', config: {},
  env: [{ name: 'PI_HOME', value: '/opt/pi' }, { name: 'PI_PROXY', redacted: true }] }, form('pi'));
assert.deepEqual(legacy.env[1], { name: 'PI_PROXY', ref: true, text: '', redacted: true });
assert.ok(err(ui.buildInstanceSave(legacy, ['pi-legacy']), 'env:1').includes('PI_PROXY'));
legacy.env[1].text = 'env:PI_PROXY_URL';
assert.deepEqual(ok(ui.buildInstanceSave(legacy, ['pi-legacy'])).env,
                 [{ name: 'PI_HOME', value: '/opt/pi' }, { name: 'PI_PROXY', ref: 'env:PI_PROXY_URL' }]);
// Unknown driver: no fields, stored config kept, env left to the server.
assert.deepEqual(ui.driverForm('future', DRIVERS), { driver: 'future', label: 'future', multi_instance: false,
                                                     env_overlay: true, fields: [] });

// Reason codes render localized (EN / DE / zh-TW); unknown codes fall back to the server's English detail.
assert.equal(ui.reasonText('secret_unresolved', 'x'), 'a secret reference (env: or keychain:) cannot be resolved');
assert.equal(ui.reasonText('no_such_code', 'English detail'), 'English detail');
ui.setLocale('de', false);
assert.equal(ui.reasonText('disabled', ''), 'die Instanz ist deaktiviert');
ui.setLocale('zh-TW', false);
assert.equal(ui.reasonText('models_unavailable', ''), '無法載入模型清單');
ui.setLocale('en', false);

// Seat models: a custom instance's own listing (gap 6), else the provider's catalog models.
const provModels = [{ id: 'p' }];
const withModels = [{ instance_id: 'local-llm', driver: 'openai_http', label: 'L', enabled: true, default: false,
                      available: true, models: [{ id: 'ornith' }] }];
assert.deepEqual(ui.seatModels({ provider: 'openai_http', instance: 'local-llm' }, [], withModels), [{ id: 'ornith' }]);
assert.deepEqual(ui.seatModels({ provider: 'pi', instance: 'pi' }, provModels, withModels), provModels);
assert.deepEqual(ui.seatModels({ provider: 'pi', instance: 'pi-x' }, provModels, withModels), provModels);

payloads.push({ action: 'instance_action', subaction: 'list', client_request_id: 'req-3i' });
payloads.push({ action: 'instance_action', subaction: 'enable', instance_id: 'pi-work', enabled: false, client_request_id: 'req-3i' });
payloads.push({ action: 'instance_action', subaction: 'delete', instance_id: 'pi-work', client_request_id: 'req-3i' });

// Seat choices: the provider's default instance first, then custom instances of the same driver only.
const list = [
  { instance_id: 'codex', driver: 'codex', label: 'Codex', enabled: true, default: true, available: true },
  { instance_id: 'opencode', driver: 'acp', label: 'OpenCode', enabled: true, default: true, available: true },
  { instance_id: 'acp', driver: 'acp', label: 'ACP', enabled: true, default: true, available: true },
  { instance_id: 'acp-gemini', driver: 'acp', label: 'Gemini', enabled: true, default: false, available: true },
  { instance_id: 'acp-off', driver: 'acp', label: 'Off', enabled: false, default: false, available: false, reason_code: 'disabled', reason: 'instance is disabled' },
];
assert.deepEqual(ui.seatInstanceChoices('opencode', list).map((i) => i.instance_id), ['opencode', 'acp-gemini', 'acp-off']);
assert.deepEqual(ui.seatInstanceChoices('codex', list).map((i) => i.instance_id), ['codex']);
assert.deepEqual(ui.seatInstanceChoices('nope', list), []);

console.log('PAYLOADS:' + JSON.stringify(payloads));
"""


def _dispatch_schema() -> Dict[str, Any]:
    return next(tool for tool in TOOLS if tool["name"] == "concile_app_dispatch")["inputSchema"]


def _schema_errors(value: Any, schema: Dict[str, Any], path: str = "$") -> List[str]:
    """The subset of JSON Schema the dispatch schema uses (type, enum, pattern, maxLength, maxItems, objects)."""
    errors: List[str] = []
    kind = schema.get("type")
    checks = {"object": dict, "array": list, "string": str, "boolean": bool}
    if kind == "integer":
        if not isinstance(value, int) or isinstance(value, bool):
            return [f"{path}: expected integer"]
    elif kind in checks and not isinstance(value, checks[kind]):
        return [f"{path}: expected {kind}, got {type(value).__name__}"]
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: {value!r} not in enum")
    if isinstance(value, str):
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errors.append(f"{path}: {value!r} does not match {schema['pattern']}")
        if len(value) > schema.get("maxLength", len(value)):
            errors.append(f"{path}: longer than {schema['maxLength']}")
    if isinstance(value, list):
        if len(value) > schema.get("maxItems", len(value)):
            errors.append(f"{path}: more than {schema['maxItems']} items")
        for i, item in enumerate(value):
            errors += _schema_errors(item, schema.get("items", {}), f"{path}[{i}]")
    if isinstance(value, dict) and kind == "object":
        props = schema.get("properties", {})
        errors += [f"{path}: missing {k}" for k in schema.get("required", []) if k not in value]
        if schema.get("additionalProperties") is False:
            errors += [f"{path}: unexpected property {k}" for k in value if k not in props]
        for k, v in value.items():
            if k in props:
                errors += _schema_errors(v, props[k], f"{path}.{k}")
    return errors


def test_ui_instance_helpers_and_dispatch_payloads_match_schema() -> None:
    proc = _run_node_esm(_HELPERS_SCRIPT.replace("__DRIVERS__", json.dumps(driver_catalog())), timeout=60)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    line = next(x for x in proc.stdout.splitlines() if x.startswith("PAYLOADS:"))
    payloads = json.loads(line[len("PAYLOADS:"):])
    assert {p["subaction"] for p in payloads} == {"list", "save", "delete", "enable"}

    schema = _dispatch_schema()
    assert schema.get("additionalProperties") is False
    for payload in payloads:
        assert not _schema_errors(payload, schema), (payload, _schema_errors(payload, schema))
        parse_request("instance_action", payload, strict=True)  # the server's validator accepts every UI payload

    # The UI refuses what the server refuses: a plain value under a secret-like name.
    with pytest.raises(ValueError) as exc:
        parse_request("instance_action", {"subaction": "save", "instance_id": "pi-x", "driver": "pi",
                                          "env": [{"name": "OPENAI_API_KEY", "value": PLAIN_SECRET}]})
    assert PLAIN_SECRET not in str(exc.value)


_BROWSER_DRIVER = r"""
const assert = require('node:assert/strict');
const { chromium } = require(process.argv[2]);
const startUrl = process.argv[3];
const sentinel = process.argv[4];
const plainSecret = process.argv[5];
const legacySecret = process.argv[6];

(async () => {
  const browser = await chromium.launch({ headless: true });
  const page = await browser.newPage({ viewport: { width: 1280, height: 1000 } });
  const pageErrors = [];
  const consoleErrors = [];
  page.on('pageerror', (e) => pageErrors.push(String(e)));
  page.on('console', (m) => { if (m.type() === 'error') consoleErrors.push(m.text()); });
  await page.goto(startUrl);

  const chip = page.locator('.ctx-chip').filter({ hasText: 'neon:' });
  assert.match(await chip.innerText({ timeout: 5000 }), /Compacted ✓ \/ 1.0M/);
  assert.match(await chip.getAttribute('title'), /Last reported context window: 1048576 tokens/);
  await page.locator('#concile-providers').click();
  const sec = page.locator('#provider-instances');
  await sec.locator('li[data-instance-id="codex"]').waitFor({ state: 'attached', timeout: 15000 });
  await sec.locator('summary').click();
  const row = (id) => sec.locator(`li[data-instance-id="${id}"]`);
  const status = (id) => row(id).locator('[data-status]').getAttribute('data-status');
  const mark = (id) => row(id).locator('.provider-mark').evaluate(el => el.style.backgroundPosition);
  const providers = ['antigravity', 'codex', 'claude', 'hermes', 'pi', 'opencode', 'acp'];
  assert.equal(new Set(await Promise.all(providers.map(mark))).size, providers.length);
  assert.equal(await mark('hermes_acp'), await mark('hermes'));
  assert.equal(await mark('pi-work'), await mark('pi'));

  // 1. List (from the catalog, no `instance_action list`): status and the localized reason of the code.
  assert.equal(await status('codex'), 'ready');
  assert.equal(await status('pi-work'), 'ready');
  assert.equal(await status('pi-off'), 'disabled');
  assert.equal(await status('pi-broken'), 'unavailable');
  assert.match(await row('pi-broken').locator('[data-reason="secret_unresolved"]').innerText(),
               /^Unavailable: a secret reference \(env: or keychain:\) cannot be resolved$/);
  assert.equal(await status('pi-legacy'), 'unavailable');
  assert.equal(await row('pi-legacy').locator('[data-reason="secret_literal"]').count(), 1);
  assert.equal(await row('codex').getByRole('button', { name: /Delete/ }).count(), 0, 'default instances cannot be deleted');
  await row('antigravity').getByRole('button', { name: 'Edit instance antigravity' }).click();
  const compact = sec.getByRole('combobox', { name: 'Context compaction' });
  assert.equal(await compact.inputValue(), 'concile_managed');
  assert.deepEqual(await compact.locator('option').allTextContents(), ['Concile threshold', 'Provider only']);
  assert.equal(await sec.getByLabel('Local limit (tokens)').count(), 1);
  assert.equal(await sec.getByLabel('Requested window (tokens)').count(), 0);
  assert.equal(await sec.locator('[data-ifocus="f:transport"]').count(), 0);
  await sec.getByLabel('Local limit (tokens)').fill('500000');
  await sec.getByRole('button', { name: 'Save' }).click();
  await compact.waitFor({ state: 'hidden', timeout: 5000 });
  await row('antigravity').getByRole('button', { name: 'Edit instance antigravity' }).click();
  assert.equal(await sec.getByLabel('Local limit (tokens)').inputValue(), '500000');
  assert.match(await chip.getAttribute('title'), /Last reported context window: 1048576 tokens/);
  await sec.getByRole('button', { name: 'Cancel' }).click();
  await row('codex').getByRole('button', { name: 'Edit instance codex' }).click();
  assert.equal(await compact.inputValue(), 'hybrid');
  assert.deepEqual(await compact.locator('option').allTextContents(), ['Hybrid', 'Provider only', 'Concile threshold']);
  assert.equal(await sec.locator('[data-ifocus="f:retry"]').count(), 0);
  const defaults = sec.getByRole('group', { name: 'Provider default' });
  await defaults.getByLabel('Requested window (tokens)').fill('1000000');
  await sec.getByRole('button', { name: 'Add model override' }).click();
  const override = sec.getByRole('group', { name: 'Model override 1' });
  await override.getByLabel('Exact model ID').fill('model-a');
  assert.equal(await override.getByLabel('Requested window (tokens)').getAttribute('placeholder'), '1000000');
  await defaults.getByLabel('Compact at (%)').fill('80');
  assert.equal(await override.getByLabel('Compact at (%)').getAttribute('placeholder'), '80');
  await override.getByLabel('Active tokens').fill('0');
  await override.getByLabel('Compact at (%)').fill('101');
  await sec.getByRole('button', { name: 'Save' }).click();
  assert.equal(await override.getByLabel('Compact at (%)').getAttribute('aria-invalid'), 'true');
  await override.getByLabel('Compact at (%)').fill('');
  // Hold a real pre-save catalog reply until the editor has closed.
  let resumeCatalog, catalogReady, catalogSent;
  const hold = new Promise(resolve => { resumeCatalog = resolve; });
  const ready = new Promise(resolve => { catalogReady = resolve; });
  const sent = new Promise(resolve => { catalogSent = resolve; });
  const delayCatalog = async route => {
    const body = route.request().postDataJSON();
    if (body.name !== 'concile_app_catalog' || !body.arguments.force_refresh) return route.continue();
    const response = await route.fetch();
    catalogReady();
    await hold;
    await route.fulfill({response});
    catalogSent();
  };
  await page.route('**/api/tool', delayCatalog);
  await page.getByRole('button', {name: /Reload models/}).click();
  await ready;
  await compact.selectOption('provider_managed');
  await sec.getByRole('button', { name: 'Save' }).click();
  await compact.waitFor({ state: 'hidden', timeout: 5000 });
  resumeCatalog();
  await sent;
  await page.unroute('**/api/tool', delayCatalog);
  await row('codex').getByRole('button', { name: 'Edit instance codex' }).click();
  assert.equal(await compact.inputValue(), 'provider_managed');
  assert.equal(await defaults.getByLabel('Requested window (tokens)').inputValue(), '1000000');
  assert.equal(await override.getByLabel('Active tokens').inputValue(), '0');
  await override.getByRole('button', { name: 'Remove override' }).click();
  assert.equal(await override.count(), 0);
  await sec.getByRole('button', { name: 'Cancel' }).click();
  await row('pi-work').getByRole('button', { name: 'Edit instance pi-work' }).click();
  const refInput = sec.getByRole('textbox', { name: 'Value 1' });
  assert.equal(await refInput.inputValue(), 'env:UI3I_PRESENT_SECRET');
  await sec.getByRole('button', { name: 'Cancel' }).click();
  // A disabled instance comes with its config and env: it can be edited while disabled.
  await row('pi-off').getByRole('button', { name: 'Edit instance pi-off' }).click();
  assert.equal(await sec.getByRole('textbox', { name: 'Value 1' }).inputValue(), 'off-tier');
  await sec.getByRole('button', { name: 'Cancel' }).click();

  // 1b. Legacy secret-looking literal: withheld, flagged, and only a reference (or removal) can be saved.
  await row('pi-legacy').getByRole('button', { name: 'Edit instance pi-legacy' }).click();
  const legacyValue = sec.getByRole('textbox', { name: 'Value 2' });
  assert.equal(await legacyValue.inputValue(), '');
  assert.equal(await legacyValue.getAttribute('aria-invalid'), 'true');
  await sec.getByRole('button', { name: 'Save' }).click();
  await page.waitForFunction(() => /PI_PROXY/.test(document.getElementById('inst-error')?.textContent || ''), null, { timeout: 5000 });
  assert.equal(await page.evaluate(() => document.activeElement?.dataset?.ifocus), 'env:1');
  await sec.getByRole('textbox', { name: 'Value 2' }).fill('env:UI3I_PRESENT_SECRET');
  await sec.getByRole('button', { name: 'Save' }).click();
  await page.waitForFunction(() => document.querySelector('li[data-instance-id="pi-legacy"] [data-status]')?.dataset.status === 'ready', null, { timeout: 8000 });

  // 2. Keyboard: open the editor from the keyboard, close it with Escape (focus returns to the opener).
  const newBtn = sec.getByRole('button', { name: '+ New instance' });
  await newBtn.focus();
  await page.keyboard.press('Enter');
  const idInput = sec.getByRole('textbox', { name: 'Instance ID' });
  await idInput.waitFor({ timeout: 5000 });
  assert.equal(await page.evaluate(() => document.activeElement?.dataset?.ifocus), 'id');
  await page.keyboard.press('Escape');
  await newBtn.waitFor({ timeout: 5000 });
  assert.equal(await page.evaluate(() => document.activeElement?.dataset?.ifocus), 'new');

  // 3. Create: a secret-looking variable refuses a plain value client-side (no dispatch, no echo).
  await newBtn.click();
  await sec.getByRole('textbox', { name: 'Instance ID' }).fill('pi-new');
  assert.equal(await sec.getByRole('combobox', { name: 'Driver' }).inputValue(), 'pi');
  await sec.getByRole('textbox', { name: 'Label' }).fill('Pi new');
  await sec.getByRole('button', { name: '+ Variable' }).click();
  await sec.getByRole('textbox', { name: 'Variable name 1' }).fill('OPENAI_API_KEY');
  const kind = sec.getByRole('combobox', { name: 'Kind 1' });
  assert.equal(await kind.inputValue(), 'ref', 'secret names switch to reference');
  assert.equal(await kind.locator('option[value="value"]').isDisabled(), true, 'plain value disabled for secret names');
  await sec.getByRole('textbox', { name: 'Value 1' }).fill(plainSecret);
  assert.equal(await sec.getByRole('textbox', { name: 'Value 1' }).getAttribute('aria-invalid'), 'true');
  const dispatches = [];
  page.on('request', (r) => { if (r.url().endsWith('/api/tool') && (r.postData() || '').includes('instance_action')) dispatches.push(r.postData()); });
  await sec.getByRole('button', { name: 'Save' }).click();
  const alert = sec.getByRole('alert');
  await page.waitForFunction(() => /OPENAI_API_KEY/.test(document.getElementById('inst-error')?.textContent || ''), null, { timeout: 5000 });
  assert.ok(!(await alert.innerText()).includes(plainSecret), 'error must not echo the value');
  assert.equal(await page.evaluate(() => document.activeElement?.dataset?.ifocus), 'env:0');
  assert.equal(dispatches.length, 0, 'a refused plain secret is never sent');
  await sec.getByRole('textbox', { name: 'Value 1' }).fill('env:UI3I_PRESENT_SECRET');
  await sec.getByRole('button', { name: 'Save' }).click();
  await row('pi-new').waitFor({ timeout: 8000 });
  assert.equal(await status('pi-new'), 'ready');
  assert.ok(dispatches.every((d) => !d.includes(plainSecret)));

  // 3b. Form from the openai_http schema: bool / int / help texts; a refused model listing shows as a reason.
  await newBtn.click();
  await sec.getByRole('combobox', { name: 'Driver' }).selectOption('openai_http');
  const baseUrl = sec.getByRole('textbox', { name: 'Base URL' });
  await baseUrl.waitFor({ timeout: 5000 });
  const helpId = await baseUrl.getAttribute('aria-describedby');
  assert.match(await page.locator(`#${helpId}`).innerText(), /API root of the OpenAI-compatible server/);
  assert.equal(await sec.getByRole('textbox', { name: 'API key (reference)' }).count(), 1);
  assert.equal(await sec.getByRole('textbox', { name: 'Default model' }).count(), 1);
  assert.equal(await sec.getByRole('textbox', { name: 'Headers (Name: value per line)' }).count(), 1);
  const insecure = sec.getByRole('checkbox', { name: 'Allow plain http to non-loopback hosts' });
  assert.equal(await insecure.isChecked(), false);
  const timeoutInput = sec.getByRole('spinbutton', { name: 'Connect timeout (seconds)' });
  assert.equal(await timeoutInput.inputValue(), '10');
  assert.equal(await sec.getByRole('button', { name: '+ Variable' }).count(), 0, 'openai_http takes no env overlay');
  await sec.getByRole('textbox', { name: 'Instance ID' }).fill('local-llm');
  await baseUrl.fill('http://127.0.0.1:9/v1');
  await timeoutInput.fill('3');
  await sec.getByRole('button', { name: 'Save' }).click();
  await row('local-llm').waitFor({ timeout: 8000 });
  assert.equal(await status('local-llm'), 'ready');
  await row('local-llm').locator('[data-reason="models_unavailable"]').waitFor({ timeout: 15000 });
  assert.match(await row('local-llm').locator('[data-reason="models_unavailable"]').innerText(),
               /^Models: the model list could not be loaded$/);

  // 4. Enable toggle.
  await row('pi-off').getByRole('checkbox', { name: 'Enable Pi off' }).check();
  await page.waitForFunction(() => document.querySelector('li[data-instance-id="pi-off"] [data-status]')?.dataset.status === 'ready', null, { timeout: 8000 });

  // 5. Seat dialog: instance choice for the pi seat; unavailable instances are disabled with their reason.
  await page.locator('.seat-cfg-card.prov-pi .seat-expand').click();
  const seatSel = page.locator('select[data-seat-instance="pi"]');
  await seatSel.waitFor({ timeout: 8000 });
  const opts = await seatSel.locator('option').evaluateAll((os) => os.map((o) => [o.value, o.disabled, o.textContent]));
  assert.deepEqual(opts.map((o) => o[0]), ['pi', 'pi-work', 'pi-off', 'pi-broken', 'pi-legacy', 'pi-new']);
  assert.equal(await seatSel.inputValue(), 'pi', 'default = the provider default instance');
  const broken = opts.find((o) => o[0] === 'pi-broken');
  assert.equal(broken[1], true);
  assert.match(broken[2], /Unavailable: a secret reference \(env: or keychain:\) cannot be resolved/);
  assert.equal(await page.locator('select[data-seat-instance="neon"]').count(), 0, 'no choice, no field');
  await seatSel.selectOption('pi-work');
  await page.waitForFunction(() => document.querySelector('select[data-seat-instance="pi"]')?.value === 'pi-work', null, { timeout: 8000 });

  // 6. Delete (confirm dialog).
  await row('pi-new').getByRole('button', { name: 'Delete instance pi-new' }).click();
  await page.locator('dialog.confirm-dialog button[value="confirm"]').click();
  await row('pi-new').waitFor({ state: 'detached', timeout: 8000 });

  // 7. No secret value anywhere in the DOM (markup or live input values).
  for (const secret of [sentinel, legacySecret]) {
    const leaked = await page.evaluate((s) => document.documentElement.outerHTML.includes(s) ||
      [...document.querySelectorAll('input, textarea')].some((el) => el.value.includes(s)), secret);
    assert.equal(leaked, false);
  }

  await page.locator('#concile-providers').click();
  // The room selector keeps an older saved cap until it changes, and sends numeric zero unchanged.
  const rounds = page.getByRole('combobox', { name: /next Autopilot run/ });
  assert.equal(await rounds.inputValue(), '20');
  assert.match(await page.locator('.route-preview').textContent(), /paid follow-ups/);
  assert.doesNotMatch(await page.locator('.route-preview').textContent(), /Group chat/);
  assert.equal(await page.locator('.auto-quick-sel').inputValue(), 'complete');
  const choices = () => rounds.locator('option').evaluateAll((os) => os.map((o) => o.value));
  assert.deepEqual(await choices(), ['0', '3', '6', '12', '20', '30', '60', '120']);
  const updateRoom = async (field, expected, change) => {
    const updated = page.waitForResponse((r) => {
      if (!r.url().endsWith('/api/tool')) return false;
      const args = r.request().postDataJSON()?.arguments;
      return args?.action === 'update_room' && args[field] === expected;
    }, { timeout: 5000 });
    await change();
    assert.equal((await updated).ok(), true);
  };
  const setRounds = (n) => updateRoom('auto_max_rounds', n, () => rounds.selectOption(String(n)));
  await setRounds(3);
  await setRounds(6);
  await setRounds(12);
  assert.deepEqual(await choices(), ['0', '3', '6', '12', '30', '60', '120']);
  await setRounds(0);
  await page.locator('#concile-providers').click();
  await updateRoom('auto_compact', false, () => page.locator('.room-runtime-bar button.auto-active').click());
  await page.locator('#concile-providers').click();
  await page.reload();
  assert.equal(await rounds.inputValue(), '0');
  assert.match(await rounds.locator('option:checked').textContent(), /∞/);
  await setRounds(120);
  await page.reload();
  assert.equal(await rounds.inputValue(), '120');

  assert.equal(pageErrors.length, 0, `page errors: ${pageErrors.join('; ')}`);
  assert.equal(consoleErrors.length, 0, `console errors: ${consoleErrors.join('; ')}`);
  await browser.close();
  console.log('INSTANCE_UI_E2E_OK');
})().catch((e) => { console.error(e); process.exit(1); });
"""


def test_browser_instance_ui_list_secret_refs_and_seat_choice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pw_path = _find_playwright_module_path()
    if not pw_path or not NODE_BIN:
        pytest.skip("Playwright/Node not installed in this environment")
    monkeypatch.setenv("UI3I_PRESENT_SECRET", SECRET_SENTINEL)
    monkeypatch.delenv("UI3I_ABSENT_SECRET", raising=False)
    srv, orch, log, httpd, thread, base = _start_isolated_http_server(tmp_path, monkeypatch)
    # The shared harness stubs `get_catalog` (no provider CLI, no workspace scan): add the real instance part
    # and a loaded provider fingerprint, so `catalog_revision` moves with the instances as in production.
    stub_catalog = orch.get_catalog
    monkeypatch.setattr(orch, "get_catalog", lambda **kw: {**stub_catalog(**kw), **orch.instances.instance_catalog(),
                                                           "catalogRevision": orch.catalog_revision()})
    monkeypatch.setattr(orch.catalog, "_catalog_version", "stub-providers")
    try:
        ref_env = [{"name": "OPENAI_API_KEY", "ref": "env:UI3I_PRESENT_SECRET"}]
        orch.save_provider_instance(instance_id="pi-work", driver="pi", label="Pi work", env=ref_env)
        orch.save_provider_instance(instance_id="pi-off", driver="pi", label="Pi off", enabled=False,
                                    env=[{"name": "PI_TIER", "value": "off-tier"}])
        orch.save_provider_instance(instance_id="pi-broken", driver="pi", label="Pi broken",
                                    env=[{"name": "PI_API_KEY", "ref": "env:UI3I_ABSENT_SECRET"}])
        # A row written before 3K with a secret-looking literal (save refuses it now): migration-free check.
        with log._write() as conn:
            conn.execute(
                "INSERT INTO provider_instances (instance_id, driver, label, config_json, env_json, enabled, "
                "created_at, updated_at) VALUES ('pi-legacy', 'pi', 'Pi legacy', '{}', ?, 1, ?, ?)",
                (json.dumps([{"name": "PI_HOME", "value": "/opt/pi"}, {"name": "PI_PROXY", "value": LEGACY_SECRET}]),
                 time.time(), time.time()))
        orch.instances.reload_provider_instances()
        room = log.create_room(
            title="Instance UI Room", auto_mode="complete", auto_max_rounds=20,
            workspace_path=str(tmp_path / "workspace"),
            seat_configs=[
                {"handle": "neon", "label": "Neon", "provider": "antigravity", "model": "gemini-4-neon",
                 "effort": "medium", "access_mode": "turbo", "enabled": True},
                {"handle": "pi", "label": "Pi", "provider": "pi", "model": "", "effort": "medium",
                 "access_mode": "full-access", "enabled": True},
            ],
        )
        log.upsert_seat_session(room["room_id"], "neon", external_thread_id="test-thread")
        log.update_seat_session_meta(room["room_id"], "neon",
                                     last_usage={"modelContextWindow": 1048576, "last": {"compacted": True}})
        cap = srv.session_manager.mint_capability()["capability"]
        driver_path = tmp_path / "instance_ui_driver_3i.cjs"
        driver_path.write_text(_BROWSER_DRIVER, encoding="utf-8")
        proc = subprocess.run(
            [NODE_BIN, str(driver_path), pw_path, f"{base}/#cap={cap}", SECRET_SENTINEL, PLAIN_SECRET, LEGACY_SECRET],
            capture_output=True, text=True, timeout=120,
        )
        if proc.returncode != 0 and ("Executable doesn't exist" in proc.stderr or "Cannot find module" in proc.stderr):
            pytest.skip(f"Chromium binary unavailable in this environment: {proc.stderr[:200]}")
        assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        assert "INSTANCE_UI_E2E_OK" in proc.stdout

        deadline = time.monotonic() + 5
        seat: Dict[str, Any] = {}
        while time.monotonic() < deadline:
            seat = next(s for s in log.get_room(room["room_id"])["seat_configs"] if s["handle"] == "pi")
            if seat.get("instance") == "pi-work":
                break
            time.sleep(0.05)
        assert seat.get("instance") == "pi-work", seat
        assert log.get_room(room["room_id"])["auto_max_rounds"] == 120
        by_id = {i["instance_id"]: i for i in orch.list_provider_instances()}
        assert by_id["antigravity"]["config"] == {
            "transport": "auto", "context_profiles": {"*": {"window_tokens": 500000}},
        }
        assert by_id["codex"]["config"] == {
            "compaction_strategy": "provider_managed",
            "context_profiles": {"*": {"window_tokens": 1000000, "compact_percent": 80}, "model-a": {"active_tokens": 0}},
        }
        assert "pi-new" not in by_id  # created, then deleted through the UI
        assert by_id["pi-off"]["enabled"] is True
        assert by_id["pi-legacy"]["available"] and by_id["pi-legacy"]["env"] == [
            {"name": "PI_HOME", "value": "/opt/pi"}, {"name": "PI_PROXY", "ref": "env:UI3I_PRESENT_SECRET"}]
        assert by_id["local-llm"]["config"]["connect_timeout_s"] == 3.0
        assert by_id["local-llm"]["models_reason_code"] == "models_unavailable"
        stored = json.dumps(orch.instances._instance_store.rows())
        assert LEGACY_SECRET not in stored and "<REDACTED>" not in stored
        assert PLAIN_SECRET not in json.dumps(log.list_rooms(limit=10))
        # Only the seven mutations were journaled; loading and re-rendering the panel journals nothing (the
        # instances come from the catalog, no `instance_action list`).
        with log._read() as conn:
            journaled = conn.execute("SELECT COUNT(*) FROM request_dedup WHERE action = 'instance_action'").fetchone()[0]
        assert journaled == 7, journaled  # save agy, codex, pi-legacy, pi-new and local-llm, enable pi-off, delete pi-new
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
        orch.close()
        log.close()
