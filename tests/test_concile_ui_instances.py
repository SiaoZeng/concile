"""Provider-instance UI (plan task 3I): instance list, secret references, seat instance choice, dispatch schema.

Layers (same harness as `test_concile_ui_ux_comprehensive.py` / `test_concile_ui_e2e.py`):
1. Node/esbuild unit tests of the pure helpers in `ui/src/provider_panel.ts` (secret-name refusal, payloads,
   seat choices) whose `instance_action` payloads are then checked against the `concile_app_dispatch` input
   schema (`additionalProperties: false`) and the server's own pre-write validation.
2. Real headless Chromium against an isolated `ConcileServer` serving the built bundle: list rendering
   (status, reason, no secret value in the DOM), client-side refusal of plain secret values, create /
   enable / delete, keyboard close, and the seat instance select (unavailable instances disabled).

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
from concile.providers.drivers import DRIVER_SPECS
from concile.server_dispatch import _validate_instance_input
from test_concile_ui_e2e import NODE_BIN, _find_playwright_module_path, _start_isolated_http_server
from test_concile_ui_ux_comprehensive import _run_node_esm

SECRET_SENTINEL = "S3CR3T-SENTINEL-3I-do-not-render"
PLAIN_SECRET = "sk-plain-secret-3I"

_HELPERS_SCRIPT = r"""
import esbuild from 'esbuild';
import assert from 'node:assert/strict';

const built = await esbuild.build({
  stdin: {
    contents: `
      export * from './src/provider_panel';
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
const pi = ui.newInstanceDraft('pi');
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
const acp = ui.newInstanceDraft('acp');
acp.instance_id = 'acp-gemini';
acp.fields = { flavor: 'generic', command: '/usr/local/bin/gemini', args: '--experimental-acp\n\n--yolo ' };
args = ok(ui.buildInstanceSave(acp, []));
assert.deepEqual(args.config, { flavor: 'generic', command: '/usr/local/bin/gemini', args: ['--experimental-acp', '--yolo'] });

// openai_http (task 3H): base_url required, api_key_ref only as reference, credential-like headers refused.
const KEY_REF = 'keychain:llm:local';  // a reference, never a key
const oh = ui.newInstanceDraft('openai_http');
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
              headers: 'X-Org: acme' };
args = ok(ui.buildInstanceSave(oh, []));
assert.deepEqual(args.config, { base_url: 'http://127.0.0.1:8013/v1', api_key_ref: KEY_REF, default_model: 'ornith',
                                headers: { 'X-Org': 'acme' } });
assert.equal(args.env, undefined, 'openai_http takes no env overlay');

// Default instances: label / enabled only (built-in config, no env).
const codex = { instance_id: 'codex', driver: 'codex', label: 'ChatGPT / Codex', enabled: true, default: true, available: true, config: {}, env: [] };
const dd = ui.draftFromInstance(codex);
dd.label = 'Codex (work)';
args = ok(ui.buildInstanceSave(dd, ['codex']));
assert.deepEqual(Object.keys(args).sort(), ['driver', 'enabled', 'instance_id', 'label', 'subaction']);
// Editing a stored custom instance keeps config keys the form does not know and shows refs, never values.
const stored = { instance_id: 'pi-work', driver: 'pi', label: 'Pi', enabled: true, default: false, available: true,
                 config: { extra: 1 }, env: [{ name: 'OPENAI_API_KEY', ref: 'env:K' }, { name: 'PI_MODEL', value: 'm' }] };
const sd = ui.draftFromInstance(stored);
assert.deepEqual(sd.env, [{ name: 'OPENAI_API_KEY', ref: true, text: 'env:K' }, { name: 'PI_MODEL', ref: false, text: 'm' }]);
const kept = ui.buildInstanceSave(sd, ['pi-work']);  // not sent to the server: `extra` is a stand-in key
assert.deepEqual(kept.args.config, { extra: 1 });

payloads.push({ action: 'instance_action', subaction: 'list', client_request_id: 'req-3i' });
payloads.push({ action: 'instance_action', subaction: 'enable', instance_id: 'pi-work', enabled: false, client_request_id: 'req-3i' });
payloads.push({ action: 'instance_action', subaction: 'delete', instance_id: 'pi-work', client_request_id: 'req-3i' });

// Seat choices: the provider's default instance first, then custom instances of the same driver only.
const list = [
  { instance_id: 'codex', driver: 'codex', label: 'Codex', enabled: true, default: true, available: true },
  { instance_id: 'opencode', driver: 'acp', label: 'OpenCode', enabled: true, default: true, available: true },
  { instance_id: 'acp', driver: 'acp', label: 'ACP', enabled: true, default: true, available: true },
  { instance_id: 'acp-gemini', driver: 'acp', label: 'Gemini', enabled: true, default: false, available: true },
  { instance_id: 'acp-off', driver: 'acp', label: 'Off', enabled: false, default: false, available: false, reason: 'instance is disabled' },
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
    proc = _run_node_esm(_HELPERS_SCRIPT, timeout=60)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    line = next(x for x in proc.stdout.splitlines() if x.startswith("PAYLOADS:"))
    payloads = json.loads(line[len("PAYLOADS:"):])
    assert {p["subaction"] for p in payloads} == {"list", "save", "delete", "enable"}

    schema = _dispatch_schema()
    assert schema.get("additionalProperties") is False
    for payload in payloads:
        drv = payload.get("driver")
        if drv is not None and drv not in DRIVER_SPECS:
            # `openai_http` arrives with task 3H; until then the schema enum (sorted DRIVER_SPECS) lacks it.
            assert drv == "openai_http", drv
            payload = {**payload, "driver": "pi"}
            assert not _schema_errors(payload, schema), _schema_errors(payload, schema)
            continue
        assert not _schema_errors(payload, schema), (payload, _schema_errors(payload, schema))
        _validate_instance_input(payload)  # the server's own pre-write checks accept every UI payload

    # The UI refuses what the server refuses: a plain value under a secret-like name.
    with pytest.raises(ValueError) as exc:
        _validate_instance_input({"action": "instance_action", "subaction": "save", "instance_id": "pi-x", "driver": "pi",
                                  "env": [{"name": "OPENAI_API_KEY", "value": PLAIN_SECRET}]})
    assert PLAIN_SECRET not in str(exc.value)


_BROWSER_DRIVER = r"""
const assert = require('node:assert/strict');
const { chromium } = require(process.argv[2]);
const startUrl = process.argv[3];
const sentinel = process.argv[4];
const plainSecret = process.argv[5];

(async () => {
  const browser = await chromium.launch({ headless: true });
  const page = await browser.newPage({ viewport: { width: 1280, height: 1000 } });
  const pageErrors = [];
  const consoleErrors = [];
  page.on('pageerror', (e) => pageErrors.push(String(e)));
  page.on('console', (m) => { if (m.type() === 'error') consoleErrors.push(m.text()); });
  await page.goto(startUrl);

  const sec = page.locator('#provider-instances');
  await sec.locator('li[data-instance-id="codex"]').waitFor({ state: 'attached', timeout: 15000 });
  await sec.locator('summary').click();
  const row = (id) => sec.locator(`li[data-instance-id="${id}"]`);
  const status = (id) => row(id).locator('[data-status]').getAttribute('data-status');

  // 1. List: default + custom instances with status; the unavailable one shows its reason.
  assert.equal(await status('codex'), 'ready');
  assert.equal(await status('pi-work'), 'ready');
  assert.equal(await status('pi-off'), 'disabled');
  assert.equal(await status('pi-broken'), 'unavailable');
  assert.match(await row('pi-broken').innerText(), /secret reference not resolvable/);
  assert.equal(await row('codex').getByRole('button', { name: /Delete/ }).count(), 0, 'default instances cannot be deleted');
  assert.equal(await row('pi-off').getByRole('button', { name: /Edit/ }).isDisabled(), true, 'no config to edit');
  await row('pi-work').getByRole('button', { name: 'Edit instance pi-work' }).click();
  const refInput = sec.getByRole('textbox', { name: 'Value 1' });
  assert.equal(await refInput.inputValue(), 'env:UI3I_PRESENT_SECRET');
  await sec.getByRole('button', { name: 'Cancel' }).click();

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

  // 4. Enable toggle.
  await row('pi-off').getByRole('checkbox', { name: 'Enable Pi off' }).check();
  await page.waitForFunction(() => document.querySelector('li[data-instance-id="pi-off"] [data-status]')?.dataset.status === 'ready', null, { timeout: 8000 });

  // 5. Seat dialog: instance choice for the pi seat; unavailable instances are disabled with their reason.
  const seatSel = page.locator('select[data-seat-instance="pi"]');
  await seatSel.waitFor({ timeout: 8000 });
  const opts = await seatSel.locator('option').evaluateAll((os) => os.map((o) => [o.value, o.disabled, o.textContent]));
  assert.deepEqual(opts.map((o) => o[0]), ['pi', 'pi-work', 'pi-off', 'pi-broken', 'pi-new']);
  assert.equal(await seatSel.inputValue(), 'pi', 'default = the provider default instance');
  const broken = opts.find((o) => o[0] === 'pi-broken');
  assert.equal(broken[1], true);
  assert.match(broken[2], /Unavailable: secret reference not resolvable/);
  assert.equal(await page.locator('select[data-seat-instance="neon"]').count(), 0, 'no choice, no field');
  await seatSel.selectOption('pi-work');
  await page.waitForFunction(() => document.querySelector('select[data-seat-instance="pi"]')?.value === 'pi-work', null, { timeout: 8000 });

  // 6. Delete (confirm dialog).
  await row('pi-new').getByRole('button', { name: 'Delete instance pi-new' }).click();
  await page.locator('dialog.confirm-dialog button[value="confirm"]').click();
  await row('pi-new').waitFor({ state: 'detached', timeout: 8000 });

  // 7. No secret value anywhere in the DOM (markup or live input values).
  const leaked = await page.evaluate((s) => document.documentElement.outerHTML.includes(s) ||
    [...document.querySelectorAll('input, textarea')].some((el) => el.value.includes(s)), sentinel);
  assert.equal(leaked, false);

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
    try:
        ref_env = [{"name": "OPENAI_API_KEY", "ref": "env:UI3I_PRESENT_SECRET"}]
        orch.save_provider_instance(instance_id="pi-work", driver="pi", label="Pi work", env=ref_env)
        orch.save_provider_instance(instance_id="pi-off", driver="pi", label="Pi off", enabled=False)
        orch.save_provider_instance(instance_id="pi-broken", driver="pi", label="Pi broken",
                                    env=[{"name": "PI_API_KEY", "ref": "env:UI3I_ABSENT_SECRET"}])
        room = log.create_room(
            title="Instance UI Room",
            workspace_path=str(tmp_path / "workspace"),
            seat_configs=[
                {"handle": "neon", "label": "Neon", "provider": "antigravity", "model": "gemini-4-neon",
                 "effort": "medium", "access_mode": "turbo", "enabled": True},
                {"handle": "pi", "label": "Pi", "provider": "pi", "model": "", "effort": "medium",
                 "access_mode": "full-access", "enabled": True},
            ],
        )
        cap = srv.session_manager.mint_capability()["capability"]
        driver_path = tmp_path / "instance_ui_driver_3i.cjs"
        driver_path.write_text(_BROWSER_DRIVER, encoding="utf-8")
        proc = subprocess.run(
            [NODE_BIN, str(driver_path), pw_path, f"{base}/#cap={cap}", SECRET_SENTINEL, PLAIN_SECRET],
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
        by_id = {i["instance_id"]: i for i in orch.list_provider_instances()}
        assert "pi-new" not in by_id  # created, then deleted through the UI
        assert by_id["pi-off"]["enabled"] is True
        assert PLAIN_SECRET not in json.dumps(log.list_rooms(limit=10))
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
        orch.close()
        log.close()
