"""Comprehensive UI/UX test suite for Concile (End-to-End, Contracts, A11y, Performance & RCA Regressions).

Covers four complementary layers:
1. Static, build, i18n, CSS, and TypeScript module unit tests (markdown XSS/MathML, utils/mentions/slash,
   SEP-1865 MCP App Bridge JSON-RPC 2.0 lifecycle) via Python + Node/esbuild.
2. Backend-to-UI HTTP/API contract tests (full room lifecycle, flags, fork/copy, attachments,
   all 5 interaction kinds, compact snapshot hashing, security headers/CSP/origin guards).
3. Real headless Chromium E2E UI/UX flows via Playwright driving all UI zones:
   Sidebar (project tree, pin/unread/rename/context menu/archive/delete), Header (toggle, title,
   workspace picker, room-wide access, layout split/stream), Provider Panel (add/remove/toggle/
   provider/model/effort/access/policy warning/runtime toggles), Slash Popup (keyboard nav, filtering,
   native_ui_only blocking, single-seat auto-prefix), Composer & Attachments, Rich Transcript
   (long-doc collapse, tables, file/image chips, decisions, telemetry, partial checkpoints, thinking,
   scroll jump-bottom), and Interactive Banners (approval, user_input, rewind, handover, recovery,
   workflow strip, worktree preview/prune, dissent, HTTP 401 auth).
4. Behavioral & runtime regression tests verifying every confirmed finding from the Toyota 5-Why RCA
   + Red-Team audit (`F-01`..`F-15`, `MISSED-1`..`MISSED-4`) stays permanently fixed.

NEVER touches `~/.concile`: all tests run in `tmp_path` on ephemeral loopback ports.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import concile_server
from concile.attachments import sanitize_preview_text
from concile.event_log import EventLog
from concile.http_transport import make_http_server
from concile.orchestrator import ConcileOrchestrator
from concile.orchestrator_common import parse_mentions
from concile.slash_commands import (
    build_capability_catalog,
    parse_slash_command,
    validate_slash_dispatch,
)

UI_DIR = REPO_ROOT / "ui"
UI_SRC_DIR = UI_DIR / "src"
DIST_HTML = UI_DIR / "dist" / "concile.html"
NODE_BIN = shutil.which("node")
ESBUILD_DIR = UI_DIR / "node_modules" / "esbuild"


def _find_playwright_module_path() -> Optional[str]:
    if not NODE_BIN:
        return None
    candidates = [
        os.environ.get("CONCILE_PLAYWRIGHT_PATH", ""),
        "/opt/homebrew/lib/node_modules/playwright",
        "/usr/local/lib/node_modules/playwright",
        str(UI_DIR / "node_modules" / "playwright"),
    ]
    for cand in candidates:
        if cand and Path(cand).exists():
            return cand
    try:
        proc = subprocess.run(
            [NODE_BIN, "-e", 'console.log(require.resolve("playwright"))'],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except Exception:  # noqa: BLE001, S110 - optional probe/cleanup in a test helper; absence is the result
        pass
    return None


def _run_node_esm(script: str, *, timeout: int = 30) -> subprocess.CompletedProcess:
    if not (NODE_BIN and ESBUILD_DIR.exists()):
        pytest.skip("Node.js or ui/node_modules/esbuild unavailable")
    return subprocess.run(
        [NODE_BIN, "--input-type=module", "-e", script],
        cwd=str(UI_DIR),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _start_isolated_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    worktrees_enabled: bool = True,
) -> Tuple[Any, ConcileOrchestrator, EventLog, Any, threading.Thread, str, Path]:
    assert DIST_HTML.is_file(), f"Built UI bundle missing: {DIST_HTML}"
    monkeypatch.setenv("CONCILE_APP_HTML", str(DIST_HTML))
    monkeypatch.setenv("CONCILE_LANG", "en")

    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir(exist_ok=True)
    ws_dir2 = tmp_path / "workspace_two"
    ws_dir2.mkdir(exist_ok=True)

    log = EventLog(db_path=tmp_path / "concile_ui_ux.db")
    orch = ConcileOrchestrator(event_log=log)
    orch.worktrees.set_enabled(worktrees_enabled)
    srv = concile_server.ConcileServer(orch)

    fake_providers = {
        "antigravity": {
            "label": "Antigravity (Gemini / Claude)",
            "available": True,
            "models": [
                {"id": "gemini-4-neon", "displayName": "Gemini 4 Neon", "defaultEffort": "medium", "efforts": ["low", "medium", "high", "xhigh"]},
                {"id": "gemini-4-carbon", "displayName": "Gemini 4 Carbon", "defaultEffort": "high", "efforts": ["low", "medium", "high", "xhigh"]},
            ],
            "defaultEffort": "medium",
            "defaultEfforts": ["low", "medium", "high", "xhigh"],
            "accessModes": [
                {"id": "read-only", "label": "Read-Only", "blocked": False},
                {"id": "workspace-edit", "label": "Accept Edits", "blocked": True},
                {"id": "turbo", "label": "Turbo Mode", "blocked": False},
            ],
        },
        "codex": {
            "label": "ChatGPT / Codex",
            "available": True,
            "models": [
                {"id": "gpt-6.2-astra", "displayName": "GPT-6.2-Astra", "defaultEffort": "medium", "efforts": ["low", "medium", "high", "xhigh"]},
            ],
            "defaultEffort": "medium",
            "defaultEfforts": ["low", "medium", "high", "xhigh"],
            "accessModes": [
                {"id": "read-only", "label": "Read-Only", "blocked": True},
                {"id": "workspace-edit", "label": "Workspace Write", "blocked": True},
                {"id": "full-access", "label": "Full Access", "blocked": False},
            ],
        },
        "claude": {
            "label": "Claude Code",
            "available": True,
            "models": [
                {"id": "claude-opus-4-6", "displayName": "Claude Opus 4.6", "defaultEffort": "medium", "efforts": ["low", "medium", "high"]},
            ],
            "defaultEffort": "medium",
            "defaultEfforts": ["low", "medium", "high"],
            "accessModes": [
                {"id": "read-only", "label": "Plan (Read-Only)", "blocked": False},
                {"id": "workspace-edit", "label": "Accept Edits", "blocked": False},
                {"id": "full-access", "label": "Full Access", "blocked": False},
            ],
        },
        "hermes": {
            "label": "Hermes Agent",
            "available": True,
            "models": [{"id": "", "displayName": "Profile default (default)", "profile": "default"}],
            "profiles": ["default"],
            "accessModes": [
                {"id": "read-only", "label": "Read-Only (Unavailable)", "blocked": True},
                {"id": "workspace-edit", "label": "Workspace Edit (Unavailable)", "blocked": True},
                {"id": "full-access", "label": "Full Access (Yolo)", "blocked": False},
            ],
        },
        "opencode": {
            "label": "OpenCode (ACP)",
            "available": True,
            "models": [{"id": "opencode-default", "displayName": "OpenCode Default"}],
            "accessModes": [
                {"id": "read-only", "label": "Read-Only", "blocked": True},
                {"id": "workspace-edit", "label": "Accept Edits", "blocked": True},
                {"id": "full-access", "label": "Full Access", "blocked": False},
            ],
        },
        "pi": {
            "label": "Pi Coding Agent (RPC)",
            "available": True,
            "models": [{"id": "pi-default", "displayName": "Pi Default"}],
            "accessModes": [
                {"id": "read-only", "label": "Read-Only", "blocked": False},
                {"id": "workspace-edit", "label": "Workspace Write", "blocked": True},
                {"id": "full-access", "label": "Full Access", "blocked": False},
            ],
        },
        "acp": {
            "label": "ACP Agent",
            "available": True,
            "models": [{"id": "acp-default", "displayName": "ACP Default"}],
            "accessModes": [
                {"id": "read-only", "label": "Read-Only", "blocked": True},
                {"id": "workspace-edit", "label": "Accept Edits", "blocked": True},
                {"id": "full-access", "label": "Full Access", "blocked": False},
            ],
        },
        "hermes_acp": {
            "label": "Hermes (ACP)",
            "available": True,
            "models": [{"id": "hermes-acp-default", "displayName": "Hermes ACP Default"}],
            "accessModes": [
                {"id": "read-only", "label": "Read-Only", "blocked": True},
                {"id": "workspace-edit", "label": "Accept Edits", "blocked": True},
                {"id": "full-access", "label": "Full Access", "blocked": False},
            ],
        },
    }

    def fake_catalog(force_refresh: bool = False, room_id: Optional[str] = None, locale: Optional[str] = None, workspace_path: Optional[str] = None) -> Dict[str, Any]:
        eff_loc = locale or "en"
        active_room = log.get_room(room_id) if room_id else log.latest_room()
        seats = (active_room or {}).get("seat_configs") or []
        policies = {c["handle"]: orch.scopes.room_seat_policy(active_room, c, eff_loc) for c in seats} if active_room else {}
        cmds = build_capability_catalog(
            locale=eff_loc,
            seat_configs=seats,
            effective_policies=policies,
            workspace_path="",
            worktrees_enabled=orch.worktrees.is_enabled(),
        )
        return {
            "locale": eff_loc,
            "providers": fake_providers,
            "workspaces": [str(ws_dir), str(ws_dir2)],
            "slashCommands": cmds,
            "catalogRevision": "ui-ux-rev-1",
            "catalogAgeSeconds": 0.1,
            "refreshing": False,
        }

    monkeypatch.setattr(orch, "get_catalog", fake_catalog)

    httpd = make_http_server(srv, host="127.0.0.1", port=0)
    bound_port = int(httpd.server_address[1])
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{bound_port}"
    for _ in range(40):
        try:
            with urllib.request.urlopen(f"{base}/health", timeout=1) as resp:
                if json.loads(resp.read().decode("utf-8")).get("ok"):
                    break
        except Exception:  # noqa: BLE001 - readiness poll; retried until the deadline
            time.sleep(0.05)
    else:
        httpd.shutdown()
        httpd.server_close()
        raise AssertionError("Isolated Concile HTTP server failed to start")
    return srv, orch, log, httpd, thread, base, ws_dir


def _exchange_session(base: str, srv: Any) -> Tuple[str, str]:
    cap = srv.session_manager.mint_capability()["capability"]
    req = urllib.request.Request(
        f"{base}/api/session/exchange",
        data=json.dumps({"capability": cap}).encode("utf-8"),
        headers={"Content-Type": "application/json", "Origin": base},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        cookie = (resp.headers.get("Set-Cookie") or "").split(";", 1)[0]
        proof = json.loads(resp.read().decode("utf-8"))["session_proof"]
    return cookie, proof


def _http_call(base: str, cookie: str, proof: str, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    req = urllib.request.Request(
        f"{base}/api/tool",
        data=json.dumps({"name": name, "arguments": arguments}).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Origin": base,
            "Cookie": cookie,
            "X-Concile-Proof": proof,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


# ===========================================================================
# Layer 1: Static Build, i18n Parity, Markdown, Utils & MCP Bridge Unit Tests
# ===========================================================================


def test_ui_bundle_in_sync_with_sources_and_budget() -> None:
    """Verify `ui/dist/concile.html` matches `ui/build.mjs` output byte-for-byte and stays within budget."""
    script = r"""
import fs from 'node:fs';
import assert from 'node:assert/strict';
import { buildUi } from './build.mjs';

const { html } = await buildUi({ write: false });
const onDisk = fs.readFileSync('./dist/concile.html', 'utf8');
assert.equal(html, onDisk, 'ui/dist/concile.html is out of sync with ui/src (run npm run build)');
const bytes = Buffer.byteLength(html, 'utf8');
const budget = JSON.parse(fs.readFileSync('./budget.json', 'utf8')).maxBundleBytes;
assert.ok(bytes > 50_000 && bytes < budget, `Unexpected bundle size: ${bytes} bytes (budget ${budget})`);
assert.ok(html.startsWith('<!doctype html>'), 'Missing doctype');
assert.ok(html.includes('<div id="app"></div>'), 'Missing #app mount');
assert.ok(!html.includes('/Users/'), 'Host path leaked into built UI bundle');
console.log('BUNDLE_SYNC_OK:' + bytes);
"""
    proc = _run_node_esm(script)
    assert proc.returncode == 0, f"Bundle sync failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "BUNDLE_SYNC_OK:" in proc.stdout


def test_ui_i18n_trilingual_parity_placeholders_and_helpers() -> None:
    """Verify EN/ZH_TW/DE key parity, `{var}` placeholder parity, and all i18n helper functions."""
    i18n_src = (UI_SRC_DIR / "i18n.ts").read_text(encoding="utf-8")
    en_block = i18n_src[i18n_src.index("const EN = {") : i18n_src.index("} as const;")]
    zh_block = i18n_src[i18n_src.index("const ZH_TW: Record<UiKey, string> = {") : i18n_src.index("const DE: Record<UiKey, string> = {")]
    de_block = i18n_src[i18n_src.index("const DE: Record<UiKey, string> = {") : i18n_src.index("const withShared")]

    def _extract_entries(block: str) -> Dict[str, str]:
        return dict(re.findall(r"'([^']+)'\s*:\s*\n?\s*'((?:\\'|[^'])*)'", block))

    en_map = _extract_entries(en_block)
    zh_map = _extract_entries(zh_block)
    de_map = _extract_entries(de_block)

    assert len(en_map) >= 150, f"Unexpectedly few EN keys parsed: {len(en_map)}"
    assert set(en_map) == set(zh_map), f"EN/ZH_TW key drift: {set(en_map) ^ set(zh_map)}"
    assert set(en_map) == set(de_map), f"EN/DE key drift: {set(en_map) ^ set(de_map)}"

    # Every `{var}` interpolation placeholder must match across all three locales.
    for key, en_val in en_map.items():
        en_vars = set(re.findall(r"\{([a-zA-Z0-9_]+)\}", en_val))
        zh_vars = set(re.findall(r"\{([a-zA-Z0-9_]+)\}", zh_map[key]))
        de_vars = set(re.findall(r"\{([a-zA-Z0-9_]+)\}", de_map[key]))
        assert en_vars == zh_vars, f"Placeholder mismatch in ZH_TW for {key}: {en_vars} vs {zh_vars}"
        assert en_vars == de_vars, f"Placeholder mismatch in DE for {key}: {en_vars} vs {de_vars}"

    # Verify zero unused i18n keys across `ui/src/*.ts`.
    non_i18n_ts = "\n".join(p.read_text(encoding="utf-8") for p in UI_SRC_DIR.glob("*.ts") if p.name != "i18n.ts")
    after_catalogs = i18n_src[i18n_src.index("const CATALOGS"):]
    unused = [k for k in en_map if f"'{k}'" not in non_i18n_ts and f'"{k}"' not in non_i18n_ts and f"'{k}'" not in after_catalogs]
    assert not unused, f"Unused i18n keys found: {unused}"

    # Runtime helper checks via esbuild + Node.
    script = r"""
import esbuild from 'esbuild';
import assert from 'node:assert/strict';

const built = await esbuild.build({
  entryPoints: ['./src/i18n.ts'],
  bundle: true,
  format: 'esm',
  platform: 'node',
  write: false,
});
const mod = await import('data:text/javascript;base64,' + Buffer.from(built.outputFiles[0].text).toString('base64'));
assert.equal(mod.normalizeLocale('en-US'), 'en');
assert.equal(mod.normalizeLocale('de_AT'), 'de');
assert.equal(mod.normalizeLocale('zh-Hant-TW'), 'zh-TW');
assert.equal(mod.normalizeLocale('tw'), 'zh-TW');
assert.equal(mod.normalizeLocale('fr'), null);
assert.equal(mod.normalizeLocale(null), null);

for (const loc of ['en', 'zh-TW', 'de']) {
  mod.setLocale(loc, false);
  assert.equal(mod.getLocale(), loc);
  for (const prov of ['antigravity', 'codex', 'claude', 'hermes', 'opencode', 'pi', 'acp', 'hermes_acp']) {
    assert.ok(mod.localizedProviderLabel(prov).length > 0);
    for (const mode of ['read-only', 'workspace-edit', 'full-access', 'turbo']) {
      assert.ok(mod.localizedAccessModeOption(prov, mode).length > 0);
      assert.ok(mod.localizedAccessBadge(prov, mode).length > 0);
    }
  }
  for (const st of ['queued', 'running', 'streaming', 'cancelled', 'interrupted', 'error']) {
    assert.ok(mod.localizedSeatStatus(st).length > 0);
  }
}
console.log('I18N_HELPERS_OK');
"""
    proc = _run_node_esm(script)
    assert proc.returncode == 0, f"i18n runtime check failed:\n{proc.stdout}\n{proc.stderr}"
    assert "I18N_HELPERS_OK" in proc.stdout


def test_ui_markdown_xss_math_tables_chips_and_streaming_splits() -> None:
    """Verify markdown rendering security (XSS/image/link neutralization), MathML, tables, chips & splitting."""
    script = r"""
import esbuild from 'esbuild';
import assert from 'node:assert/strict';
import { createKatexMathmlOnlyPlugin } from './build.mjs';

const built = await esbuild.build({
  entryPoints: ['./src/markdown.ts'],
  bundle: true,
  format: 'esm',
  platform: 'node',
  plugins: [createKatexMathmlOnlyPlugin()],
  write: false,
});
const md = await import('data:text/javascript;base64,' + Buffer.from(built.outputFiles[0].text).toString('base64'));

// 1. Raw HTML / XSS vectors MUST be escaped and javascript: links stripped
const xssRawHtml = md.renderMarkdownHtml('<script>alert(1)</script><img src=x onerror=alert(2)>');
assert.ok(!xssRawHtml.includes('<script>'), xssRawHtml);
assert.ok(!xssRawHtml.includes('<img'), xssRawHtml);
const xssLinkHtml = md.renderMarkdownHtml('Safe text [click](javascript:alert(3))');
assert.ok(!xssLinkHtml.includes('javascript:'), xssLinkHtml);
assert.ok(!xssLinkHtml.includes('<a '), xssLinkHtml);

// 2. Remote images MUST render as clickable `.md-image-chip` anchors, NEVER auto-loading `<img>`
const imgHtml = md.renderMarkdownHtml('![diagram](https://example.com/chart.png)');
assert.ok(!imgHtml.includes('<img'), imgHtml);
assert.ok(imgHtml.includes('class="md-image-chip"'), imgHtml);
assert.ok(imgHtml.includes('data-ext-href="https://example.com/chart.png"'), imgHtml);

// 3. file:// and customization:// links render clean chips; unknown schemes collapse to plain text
const chipHtml = md.renderMarkdownHtml('[app](file:///tmp/app.py) [ext](customization://foo) [bad](data:text/html,hi)');
assert.ok(chipHtml.includes('class="md-file-chip"'), chipHtml);
assert.ok(chipHtml.includes('data-file-uri="file:///tmp/app.py"'), chipHtml);
assert.ok(chipHtml.includes('class="md-plugin-chip"'), chipHtml);
assert.ok(!chipHtml.includes('data:text/html'), chipHtml);

// 4. Math inside link attributes cannot break out of HTML attributes
const attrMath = md.renderMarkdownHtml('[link](https://example.com/?q=$x^2$ "title $y$")');
assert.ok(!attrMath.includes('CONCILEMATH'), attrMath);
assert.ok(attrMath.includes('href="https://example.com/'), attrMath);

// 5. Currency `$100` & code blocks untouched; real LaTeX renders MathML
const mathHtml = md.renderMarkdownHtml('Price is $100 and `$a+b$` in code, math is $a + b = c$.');
assert.ok(mathHtml.includes('$100'), mathHtml);
assert.ok(mathHtml.includes('<code>$a+b$</code>'), mathHtml);
assert.ok(mathHtml.includes('<math'), mathHtml);

// 6. GFM tables wrapped in `.md-table-wrap` with alignment preserved
const tblHtml = md.renderMarkdownHtml('| Col A | Col B |\n| :--- | ---: |\n| 1 | 2 |');
assert.ok(tblHtml.includes('<div class="md-table-wrap"><table>'), tblHtml);
assert.ok(tblHtml.includes('text-align:right'), tblHtml);

// 7. Activity-log preamble collapse (>=5 lines) outside code fences only
const logs = ['Analyzed a.ts', 'Ran npm test', 'Edited b.ts', 'Searched foo', 'Viewed c.ts', '', 'Actual answer.'].join('\n');
const logHtml = md.renderMarkdownHtml(logs, false);
assert.ok(logHtml.includes('<details class="md-log-collapse">'), logHtml);
const fencedLogs = '```\n' + logs + '\n```';
const fencedHtml = md.renderMarkdownHtml(fencedLogs, false);
assert.ok(!fencedHtml.includes('<details class="md-log-collapse">'), fencedHtml);

// 8. Partial closing fence trimming & stable prefix splitting
assert.equal(md.trimPartialClosingFence('```ts\nconst x = 1;\n``'), '```ts\nconst x = 1;');
const split = md.splitStableMarkdownPrefix('Para 1\n\n```js\nlet a = 1;\n```\n\nTail para');
assert.ok(split.frozen.includes('Para 1') && split.frozen.includes('let a = 1;'));
assert.equal(split.tail, 'Tail para');
const splitTable = md.splitStableMarkdownPrefix('| a | b |\n| - | - |\n| 1 | 2 |\n\n| 3 | 4 |');
assert.equal(splitTable.frozen, '');

console.log('MARKDOWN_TESTS_OK');
"""
    proc = _run_node_esm(script)
    assert proc.returncode == 0, f"Markdown unit tests failed:\n{proc.stdout}\n{proc.stderr}"
    assert "MARKDOWN_TESTS_OK" in proc.stdout


def test_ui_utils_handles_mentions_parity_and_slash_parsers() -> None:
    """Verify UI handle derivation, mention target parity with backend `parse_mentions`, and slash parsers."""
    seats = [
        {"handle": "neon", "label": "Gemini 4 Neon", "provider": "antigravity", "model": "gemini-4-neon", "effort": "medium", "access_mode": "turbo", "profile": "", "enabled": True},
        {"handle": "astra", "label": "GPT-6.2-Astra", "provider": "codex", "model": "gpt-6.2-astra", "effort": "medium", "access_mode": "full-access", "profile": "", "enabled": True},
        {"handle": "claude", "label": "Claude Code", "provider": "claude", "model": "opus", "effort": "medium", "access_mode": "full-access", "profile": "", "enabled": False},
    ]
    cases = [
        ("hello world", False, ["neon", "astra"]),
        ("@neon check this", True, ["neon"]),
        ("@agy check this", True, ["neon"]),
        ("@gpt check this", True, ["astra"]),
        ("@all review", True, ["neon", "astra"]),
        ("@alle review", True, ["neon", "astra"]),
        ("@全部 review", True, ["neon", "astra"]),
        ("@claude ping", True, []),  # disabled seat -> rejected
        ("@nonexistent ping", True, []),  # unknown seat -> rejected
    ]
    # Verify backend parity expectations first
    for prompt, _is_m, expected in cases:
        if expected or not _is_m:
            got = [c["handle"] for c in parse_mentions(prompt, seats)]
            assert got == expected, f"Backend parse_mentions mismatch for {prompt!r}: {got} != {expected}"
        else:
            with pytest.raises(ValueError):
                parse_mentions(prompt, seats)

    script = f"""
import esbuild from 'esbuild';
import assert from 'node:assert/strict';

const built = await esbuild.build({{
  entryPoints: ['./src/utils.ts'],
  bundle: true,
  format: 'esm',
  platform: 'node',
  write: false,
}});
const u = await import('data:text/javascript;base64,' + Buffer.from(built.outputFiles[0].text).toString('base64'));

const seats = {json.dumps(seats)};
const cases = {json.dumps(cases)};
for (const [prompt, expectedMention, expectedHandles] of cases) {{
  const res = u.resolvePreviewTargets(prompt, seats);
  assert.equal(res.isMention, expectedMention, `isMention mismatch for ${{prompt}}`);
  assert.deepEqual(res.targets.map((s) => s.handle), expectedHandles, `targets mismatch for ${{prompt}}`);
}}

// Handle derivation & sanitization
assert.equal(u.sanitizeHandleInput('  @My_Seat!! '), 'my_seat');
assert.equal(u.deriveModelHandleBase('antigravity', 'gemini-4-neon'), 'neon');
assert.equal(u.deriveModelHandleBase('antigravity', 'gemini-2.5-pro-latest'), 'gemini-2.5-pro');
assert.equal(u.deriveModelHandleBase('hermes', '', {{ profile: 'research' }}), 'research');
assert.equal(u.pickUniqueHandle('neon', new Set(['neon', 'neon-2'])), 'neon-3');

// Active slash detection
assert.deepEqual(u.detectActiveSlash('/goal'), {{ cmd: 'goal', sub: 'status' }});
assert.deepEqual(u.detectActiveSlash('/goal clear'), {{ cmd: 'goal', sub: 'clear' }});
assert.deepEqual(u.detectActiveSlash('/goal -- clear the cache'), {{ cmd: 'goal', sub: '' }});
assert.deepEqual(u.detectActiveSlash('@astra /plan on'), {{ cmd: 'plan', sub: 'on' }});
assert.deepEqual(u.detectActiveSlash('@neon /btw quick q'), {{ cmd: 'btw', sub: '' }});
assert.equal(u.detectActiveSlash('regular prompt'), null);

// Formatters
assert.equal(u.formatBytes(512), '512 B');
assert.equal(u.formatBytes(2048), '2.0 KB');
assert.equal(u.formatBytes(2 * 1024 * 1024), '2.0 MB');
assert.equal(u.formatHandoverStep({{ index: 1, title: 'Verify', status: 'pending' }}), '#2 Verify (pending)');
assert.ok(u.formatRemainingBudget({{ tokens: 5000, usd: 1.5, seconds: 90 }}).includes('$1.50'));
assert.equal(u.formatTargetPolicy({{ effective_access_mode: 'read-only', policy_hash: 'abcdef123456' }}), 'read-only (abcdef12)');
console.log('UTILS_TESTS_OK');
"""
    proc = _run_node_esm(script)
    assert proc.returncode == 0, f"Utils tests failed:\n{proc.stdout}\n{proc.stderr}"
    assert "UTILS_TESTS_OK" in proc.stdout


def test_ui_mcp_app_bridge_jsonrpc_protocol_lifecycle() -> None:
    """Verify SEP-1865 MCP App Bridge handshake, tool calls, progress reset, openLink, ping, teardown & abort."""
    script = r"""
import esbuild from 'esbuild';
import assert from 'node:assert/strict';

const built = await esbuild.build({
  entryPoints: ['./src/mcp_app_bridge.ts'],
  bundle: true,
  format: 'esm',
  platform: 'node',
  write: false,
});
const { App, LATEST_PROTOCOL_VERSION } = await import(
  'data:text/javascript;base64,' + Buffer.from(built.outputFiles[0].text).toString('base64')
);

const sent = [];
const transport = {
  onmessage: undefined,
  started: false,
  closed: false,
  start() { this.started = true; },
  close() { this.closed = true; },
  send(msg) {
    sent.push(msg);
    if (msg.method === 'ui/initialize') {
      queueMicrotask(() => this.onmessage?.({
        jsonrpc: '2.0',
        id: msg.id,
        result: {
          hostInfo: { name: 'Host', version: '1.0' },
          hostCapabilities: { openLink: true },
          hostContext: { theme: 'light', locale: 'en' },
        },
      }));
    } else if (msg.method === 'tools/call') {
      const token = msg.params?._meta?.progressToken;
      queueMicrotask(() => {
        if (token !== undefined) {
          this.onmessage?.({ jsonrpc: '2.0', method: 'notifications/progress', params: { progressToken: token, progress: 1 } });
        }
        this.onmessage?.({ jsonrpc: '2.0', id: msg.id, result: { structuredContent: { ok: true } } });
      });
    } else if (msg.method === 'ui/open-link') {
      queueMicrotask(() => this.onmessage?.({ jsonrpc: '2.0', id: msg.id, result: {} }));
    }
  },
};

const app = new App({ name: 'Concile', version: '1.1.0' }, {}, { autoResize: false, strict: true });
let ctxChanged = null;
let toolResultSeen = null;
let tornDown = false;
app.onhostcontextchanged = (p) => { ctxChanged = p; };
app.ontoolresult = (p) => { toolResultSeen = p; };
app.onteardown = () => { tornDown = true; return { cleaned: true }; };

await app.connect(transport);
assert.equal(transport.started, true);
assert.equal(sent[0].method, 'ui/initialize');
assert.equal(sent[0].params.protocolVersion, LATEST_PROTOCOL_VERSION);
assert.equal(sent[1].method, 'ui/notifications/initialized');

const toolRes = await app.callServerTool({ name: 'concile_app_state', arguments: {} });
assert.deepEqual(toolRes.structuredContent, { ok: true });

await app.openLink({ url: 'https://example.com' });

// Host -> App notifications & requests
transport.onmessage({ jsonrpc: '2.0', method: 'ui/notifications/host-context-changed', params: { theme: 'dark' } });
assert.equal(ctxChanged.theme, 'dark');
assert.equal(app.getHostContext().theme, 'dark');
assert.equal(app.getHostContext().locale, 'en');

transport.onmessage({ jsonrpc: '2.0', method: 'ui/notifications/tool-result', params: { structuredContent: { room: { room_id: 'r1' } } } });
assert.equal(toolResultSeen.structuredContent.room.room_id, 'r1');

transport.onmessage({ jsonrpc: '2.0', id: 'h-ping', method: 'ping' });
transport.onmessage({ jsonrpc: '2.0', id: 'h-td', method: 'ui/resource-teardown', params: {} });
await new Promise((r) => setTimeout(r, 15));
assert.ok(sent.some((m) => m.id === 'h-ping' && m.result), 'Host ping must receive empty result');
assert.ok(tornDown && sent.some((m) => m.id === 'h-td' && m.result?.cleaned === true), 'Teardown must reply');

// AbortSignal cancellation sends notifications/cancelled
const ac = new AbortController();
const slowTransport = { ...transport, send(msg) { sent.push(msg); } };
const app2 = new App({ name: 'Concile', version: '1.1.0' }, {}, { autoResize: false });
const pInit = app2.connect(slowTransport, { signal: ac.signal });
await Promise.resolve();
ac.abort(new Error('user-cancel'));
await assert.rejects(pInit, /user-cancel/);
await new Promise((r) => setTimeout(r, 10));
assert.ok(sent.some((m) => m.method === 'notifications/cancelled'));

await app.close();
assert.equal(transport.closed, true);
console.log('MCP_BRIDGE_OK');
"""
    proc = _run_node_esm(script)
    assert proc.returncode == 0, f"MCP bridge tests failed:\n{proc.stdout}\n{proc.stderr}"
    assert "MCP_BRIDGE_OK" in proc.stdout


# ===========================================================================
# Layer 2: Backend-to-UI HTTP & API Contract Coverage
# ===========================================================================


def test_http_ui_ux_full_room_management_attachments_and_security(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify HTTP security headers, room CRUD/flags/fork/copy/decision, attachments, and compact polling."""
    srv, orch, log, httpd, thread, base, ws_dir = _start_isolated_server(tmp_path, monkeypatch)
    try:
        # 1. Security headers + ETag 304
        with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
            etag = resp.headers.get("ETag", "")
            assert resp.headers.get("X-Content-Type-Options") == "nosniff"
            assert resp.headers.get("Referrer-Policy") == "no-referrer"
            csp = resp.headers.get("Content-Security-Policy", "")
            assert "default-src 'none'" in csp and "connect-src 'self'" in csp
        req304 = urllib.request.Request(f"{base}/", headers={"If-None-Match": etag})
        with pytest.raises(urllib.error.HTTPError) as e304:
            urllib.request.urlopen(req304, timeout=5)
        assert e304.value.code == 304

        # 2. 401 unauthenticated, 403 cross-origin, 415 wrong content-type
        with pytest.raises(urllib.error.HTTPError) as e401:
            urllib.request.urlopen(
                urllib.request.Request(
                    f"{base}/api/tool",
                    data=b'{"name":"concile_app_state","arguments":{}}',
                    headers={"Content-Type": "application/json", "Origin": base},
                    method="POST",
                ),
                timeout=5,
            )
        assert e401.value.code == 401

        with pytest.raises(urllib.error.HTTPError) as e403:
            urllib.request.urlopen(
                urllib.request.Request(
                    f"{base}/api/tool",
                    data=b"{}",
                    headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
                    method="POST",
                ),
                timeout=5,
            )
        assert e403.value.code == 403

        cookie, proof = _exchange_session(base, srv)

        with pytest.raises(urllib.error.HTTPError) as e415:
            urllib.request.urlopen(
                urllib.request.Request(
                    f"{base}/api/tool",
                    data=b"action=send",
                    headers={"Content-Type": "text/plain", "Origin": base, "Cookie": cookie, "X-Concile-Proof": proof},
                    method="POST",
                ),
                timeout=5,
            )
        assert e415.value.code == 415

        # 3. Room CRUD: create -> update -> flags (pin/unread/archive) -> fork -> copy -> decision -> delete
        r1 = _http_call(base, cookie, proof, "concile_app_dispatch", {
            "action": "create_room", "title": "Room One", "workspace": str(ws_dir), "layout": "stream",
        })["structuredContent"]["room"]
        r2 = _http_call(base, cookie, proof, "concile_app_dispatch", {
            "action": "create_room", "title": "Room Two", "workspace": str(ws_dir), "layout": "split",
        })["structuredContent"]["room"]
        rid1, rid2 = r1["room_id"], r2["room_id"]

        upd = _http_call(base, cookie, proof, "concile_app_dispatch", {
            "action": "update_room", "room_id": rid1, "title": "Room One Renamed",
            "layout": "split", "serial_writers": True, "mcp_profile": "full",
            "auto_mode": "consensus", "auto_max_rounds": 20, "auto_compact": False,
        })["structuredContent"]["room"]
        assert upd["title"] == "Room One Renamed"
        assert upd["layout"] == "split"
        assert upd["serial_writers"] is True
        assert upd["mcp_profile"] == "full"
        assert upd["auto_mode"] == "consensus"
        assert upd["auto_max_rounds"] == 20
        assert upd["auto_compact"] is False

        dec = _http_call(base, cookie, proof, "concile_app_dispatch", {
            "action": "record_decision", "room_id": rid1, "prompt": "@neon: Ship v2 schema",
        })["structuredContent"]
        assert any(e["kind"] == "decision" and "Ship v2 schema" in e["content"] for e in dec["events"])

        for mode, expected in [("room_id", rid1), ("workspace", str(ws_dir)), ("markdown", "Ship v2 schema")]:
            cp = _http_call(base, cookie, proof, "concile_app_dispatch", {
                "action": "copy_room", "room_id": rid1, "copy_mode": mode,
            })["structuredContent"]
            assert expected in cp["copied_text"]

        forked = _http_call(base, cookie, proof, "concile_app_dispatch", {
            "action": "fork_room", "room_id": rid1, "layout": "stream",
        })["structuredContent"]
        assert forked["room"]["room_id"] != rid1
        assert forked["room"]["layout"] == "stream"
        assert any(e["kind"] == "decision" for e in forked["events"])

        # Archiving active room auto-switches to a non-archived room
        arch = _http_call(base, cookie, proof, "concile_app_dispatch", {
            "action": "set_room_flags", "room_id": rid1, "archived": True,
        })["structuredContent"]
        assert arch["room"]["room_id"] != rid1

        # 4. Attachments upload, deduplicate, reject HTML, delete
        att_res = _http_call(base, cookie, proof, "concile_app_dispatch", {
            "action": "upload_attachment",
            "room_id": rid2,
            "filename": "notes.txt",
            "mime_type": "text/plain",
            "base64_data": base64.b64encode(b"hello attachment\n").decode("ascii"),
        })["structuredContent"]
        att_id = att_res["attachment"]["attachment_id"]
        assert any(a["attachment_id"] == att_id for a in att_res["attachments"])

        bad_att = _http_call(base, cookie, proof, "concile_app_dispatch", {
            "action": "upload_attachment",
            "room_id": rid2,
            "filename": "evil.html",
            "mime_type": "text/html",
            "base64_data": base64.b64encode(b"<script>x</script>").decode("ascii"),
        })
        assert bad_att.get("isError") is True

        del_att = _http_call(base, cookie, proof, "concile_app_dispatch", {
            "action": "delete_attachment", "room_id": rid2, "attachment_id": att_id,
        })["structuredContent"]
        assert del_att["deleted"] is True
        assert all(a["attachment_id"] != att_id for a in del_att["attachments"])

        # 5. Compact polling: known_rooms_hash / known_runs_hash omit lists, known_version returns unchanged
        st1 = _http_call(base, cookie, proof, "concile_app_state", {"room_id": rid2, "compact": True})["structuredContent"]
        assert "schedules" not in st1
        st2 = _http_call(base, cookie, proof, "concile_app_state", {
            "room_id": rid2, "compact": True, "known_version": st1["state_version"],
            "known_rooms_hash": st1["rooms_hash"], "known_runs_hash": st1["runs_hash"],
        })["structuredContent"]
        assert st2.get("unchanged") is True

        # 6. Delete room
        del_res = _http_call(base, cookie, proof, "concile_app_dispatch", {
            "action": "delete_room", "room_id": rid2,
        })["structuredContent"]
        assert all(r["room_id"] != rid2 for r in del_res["rooms"])
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
        orch.close()
        log.close()


# ===========================================================================
# Layer 3: Real Headless Chromium E2E UI/UX Flows (All Previously Uncovered UI)
# ===========================================================================


def test_browser_comprehensive_ui_ux_surfaces_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Real Chromium E2E covering Sidebar, Header, Provider Panel, Slash Popup, Attachments, Rich Transcript, Scroll & Banners."""
    pw_path = _find_playwright_module_path()
    if not pw_path or not NODE_BIN:
        pytest.skip("Playwright/Node not installed in this environment")

    srv, orch, log, httpd, thread, base, ws_dir = _start_isolated_server(tmp_path, monkeypatch)
    try:
        def fake_reply(prompt: str, **kw: Any) -> Dict[str, Any]:
            return {
                "response": (
                    "## Summary\n\n"
                    "| Metric | Value |\n| :--- | ---: |\n| Latency | 42ms |\n\n"
                    "See [main.ts](file:///tmp/main.ts) and ![chart](https://example.com/plot.png)."
                ),
                "thinking": "Checked schema and verified latency measurements.",
                "thread_id": "thr-ui-ux-1",
                "transport": "mock",
                "model": "gemini-4-neon",
                "usage": {"input_tokens": 1200, "output_tokens": 350, "total_tokens": 1550, "modelContextWindow": 100000, "last": {"totalTokens": 1550}},
                "cost_usd": 0.0123,
                "changed_files": ["ui/src/main.ts"],
            }

        monkeypatch.setattr(orch.agy, "run_warm_turn", fake_reply)
        monkeypatch.setattr(orch.agy, "run_turn", fake_reply)
        monkeypatch.setattr(orch.codex, "run_turn", fake_reply)
        monkeypatch.setattr(orch.claude, "run_turn", fake_reply)

        room1 = log.create_room(
            title="Primary UX Room",
            workspace_path=str(ws_dir),
            seat_configs=[
                {"handle": "neon", "label": "Gemini 4 Neon", "provider": "antigravity", "model": "gemini-4-neon", "effort": "medium", "access_mode": "turbo", "enabled": True},
                {"handle": "astra", "label": "GPT-6.2-Astra", "provider": "codex", "model": "gpt-6.2-astra", "effort": "medium", "access_mode": "full-access", "enabled": True},
            ],
            default_access_mode="full-access",
        )
        rid1 = room1["room_id"]
        room2 = log.create_room(
            title="Second Room",
            workspace_path=str(ws_dir),
            seat_configs=room1["seat_configs"],
            default_access_mode="full-access",
        )
        rid2 = room2["room_id"]

        # Seed rich transcript items into room1: long user doc (>2600 chars), partial checkpoint, dissent run,
        # approval/user_input/rewind/handover/recovery banners, workflow pill.
        ctrl_dir = tmp_path / "ux_ctrl"
        ctrl_dir.mkdir()
        stop_ctrl = threading.Event()
        decisions: Dict[str, Dict[str, Any]] = {}

        def _ctrl_loop() -> None:
            while not stop_ctrl.is_set():
                if (ctrl_dir / "seed_rich_transcript").exists():
                    (ctrl_dir / "seed_rich_transcript").unlink()
                    log.append_event(rid1, author_seat="user", kind="question", content=("Long prompt line. " * 200))
                    log.append_event(
                        rid1,
                        author_seat="astra",
                        kind="system_note",
                        content="Partial output before timeout.",
                        metadata={"partial_checkpoint": True, "provider": "codex", "model": "gpt-6.2-astra", "terminal_status": "interrupted", "error": "Turn timed out"},
                    )
                    # Add several filler messages so scroll overflow occurs for jump-bottom-btn test
                    for i in range(12):
                        log.append_event(
                            rid1,
                            author_seat="neon",
                            kind="proposal",
                            round_id=f"rnd_fill_{i}",
                            content=f"### Block {i}\n\n" + ("Detailed verification paragraph.\n\n" * 6),
                            metadata={"provider": "antigravity", "model": "gemini-4-neon", "effort": "high", "access_mode": "turbo", "usage": {"input_tokens": 500, "output_tokens": 200, "total_tokens": 700}, "cost_usd": 0.005, "changed_files": ["a.py", "b.py"], "plan_steps": ["s1", "s2"]},
                        )
                    (ctrl_dir / "rich_seeded").write_text("1")

                if (ctrl_dir / "seed_banners").exists():
                    (ctrl_dir / "seed_banners").unlink()
                    pol_hash = orch.scopes.compute_seat_policy_hash(rid1, "astra")
                    # 1. Approval interaction (with live waiter + matching provider_request_id so Approve resolves cleanly)
                    inter_app = orch.ledger.create_interaction(
                        room_id=rid1, seat_handle="astra", kind="approval",
                        provider_request_id="req-app-1",
                        payload={"method": "exec/command", "params": {"command": "pytest -q"}},
                        scope={"seat_handle": "astra", "policy_hash": pol_hash, "provider_request_id": "req-app-1"},
                        ttl_seconds=120.0,
                    )
                    ev_w = threading.Event()
                    with orch.interactions._waiters_lock:
                        orch.interactions._waiters[inter_app["interaction_id"]] = (ev_w, {})

                    # 2. Multi-question user_input interaction (tests F-11c Enter submit + whitespace rejection + F-02 alert coexistence)
                    inter_ui = orch.ledger.create_interaction(
                        room_id=rid1, seat_handle="astra", kind="user_input",
                        provider_request_id="req-ui-1",
                        payload={
                            "method": "item/tool/requestUserInput",
                            "params": {
                                "questions": [
                                    {"id": "q1", "question": "Pick deployment mode", "options": [{"label": "Canary"}, {"label": "Full"}]},
                                    {"id": "q2", "question": "Release note"},
                                ],
                            },
                        },
                        scope={"seat_handle": "astra", "policy_hash": pol_hash, "provider_request_id": "req-ui-1"},
                        ttl_seconds=120.0,
                    )
                    ev_w2 = threading.Event()
                    with orch.interactions._waiters_lock:
                        orch.interactions._waiters[inter_ui["interaction_id"]] = (ev_w2, {})

                    # Empty object forms require an explicit human decision. A missing schema
                    # or unsupported field set must never become a one-click approval.
                    for key, schema in (
                        ("explicit", {"type": "object", "properties": {}}),
                        ("missing", {"type": "object"}),
                        ("restricted", {"type": "object", "properties": {}}),
                        ("incomplete", {"type": "object", "properties": {}, "required": ["absent"]}),
                        ("unsupported", {"type": "object", "properties": {"nested": {"type": "object"}}}),
                    ):
                        request_id = "form-" + key
                        pending = orch.ledger.create_interaction(
                            room_id=rid1, seat_handle="astra", kind="user_input", provider_request_id=request_id,
                            payload={"method": "mcpServer/elicitation/request", "params": {
                                "mode": "form", "message": "Fixture decision " + key, "requestedSchema": schema,
                            }},
                            scope={"seat_handle": "astra", "policy_hash": pol_hash, "provider_request_id": request_id,
                                   "allowed_decisions": ["cancel"] if key == "restricted" else ["submit", "cancel"]},
                            ttl_seconds=120.0,
                        )
                        with orch.interactions._waiters_lock:
                            decisions[key] = {}
                            orch.interactions._waiters[pending["interaction_id"]] = (threading.Event(), decisions[key])

                    # 3. Rewind confirm interaction (git_verified=False -> chat_and_files disabled)
                    evs = log.list_events(rid1, limit=200)
                    latest_seq = evs[-1]["seq"] if evs else 0
                    orch.ledger.create_interaction(
                        room_id=rid1, seat_handle="astra", kind="rewind_confirm",
                        payload={"target_seq": max(1, latest_seq - 2), "rewind_scope": "chat_only", "git_verified": False, "reason": "User requested rewind"},
                        scope={"latest_seq": latest_seq, "rewind_scope": "chat_only"},
                        ttl_seconds=120.0,
                    )

                    # 4. Workflow pill in verifying state
                    orch.workflows.start_workflow(
                        room_id=rid1, kind="teamwork", objective="Ship UI tests",
                        builder_seat="neon", verifier_seat="astra",
                    )
                    (ctrl_dir / "banners_seeded").write_text("1")

                time.sleep(0.03)

        ctrl_thread = threading.Thread(target=_ctrl_loop, daemon=True)
        ctrl_thread.start()

        cap = srv.session_manager.mint_capability()["capability"]
        start_url = f"{base}/#cap={cap}"
        upload_file = tmp_path / "sample.json"
        upload_file.write_text('{"name": "a & b"}', encoding="utf-8")

        driver_path = tmp_path / "comprehensive_ux_driver.cjs"
        driver_path.write_text(
            r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require(process.argv[2]);

const startUrl = process.argv[3];
const ctrlDir = process.argv[4];
const uploadPath = process.argv[5];
const rid1 = process.argv[6];
const rid2 = process.argv[7];

function signalAndWait(trigger, ack, timeoutMs = 8000) {
  fs.writeFileSync(path.join(ctrlDir, trigger), '1');
  const t0 = Date.now();
  while (Date.now() - t0 < timeoutMs) {
    if (fs.existsSync(path.join(ctrlDir, ack))) {
      fs.unlinkSync(path.join(ctrlDir, ack));
      return;
    }
    Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 20);
  }
  throw new Error(`Timeout waiting for ${ack}`);
}

(async () => {
  const browser = await chromium.launch({ headless: true });
  const context = await browser.newContext({ viewport: { width: 1280, height: 840 } });
  const page = await context.newPage();
  const pageErrors = [];
  const toolCalls = [];
  page.on('pageerror', (e) => pageErrors.push(String(e)));
  page.on('request', (req) => {
    if (req.url().endsWith('/api/tool') && req.method() === 'POST') {
      try {
        toolCalls.push(JSON.parse(req.postData() || '{}'));
      } catch {}
    }
  });

  await page.goto(startUrl, { waitUntil: 'domcontentloaded' });
  await page.waitForSelector('#concile-composer', { timeout: 10000 });
  await page.waitForSelector(`.room-item[data-room-id="${rid1}"]`, { timeout: 8000 });

  // Verify F-11a canvas tabIndex=-1 & F-11d room-item keyboard focusability
  assert.equal(await page.locator('.canvas').evaluate((el) => el.tabIndex), -1, '.canvas must have tabIndex=-1');
  const r1Item = page.locator(`.room-item[data-room-id="${rid1}"]`);
  assert.equal(await r1Item.evaluate((el) => el.tabIndex), 0, '.room-item must have tabIndex=0');
  await r1Item.focus();
  await r1Item.press('Enter');
  await page.waitForFunction(
    (id) => document.querySelector(`.room-item[data-room-id="${id}"]`)?.classList.contains('active'),
    rid1,
    { timeout: 6000 },
  );

  // --- 1. Header: Sidebar toggle, title edit + Escape revert, custom workspace autofocus & Escape, layout Split/Chat ---
  await page.locator('.header .icon-btn').first().click();
  await page.waitForFunction(() => document.querySelector('.sidebar')?.classList.contains('collapsed'), undefined, { timeout: 3000 });
  await page.locator('.header .icon-btn').first().click();
  await page.waitForFunction(() => !document.querySelector('.sidebar')?.classList.contains('collapsed'), undefined, { timeout: 3000 });

  const titleInp = page.locator('.header .title-input');
  await titleInp.fill('Primary UX Edited');
  await titleInp.press('Enter');
  await page.waitForFunction(
    (id) => document.querySelector(`.room-item[data-room-id="${id}"] .room-item-title`)?.textContent === 'Primary UX Edited',
    rid1,
    { timeout: 5000 },
  );
  // Title Escape cancels unsaved edits (F-07)
  await titleInp.fill('Transient Unsaved Title');
  await titleInp.press('Escape');
  assert.equal(await titleInp.inputValue(), 'Primary UX Edited', 'Escape on title input must revert');

  // Custom workspace editor autofocus & Escape cancel (F-07 + MISSED-4)
  await page.locator('.header .ws-picker select').selectOption('__custom__');
  await page.waitForSelector('.header .ws-picker input', { timeout: 3000 });
  assert.equal(
    await page.evaluate(() => Boolean(document.activeElement?.closest('.ws-picker') && document.activeElement?.tagName === 'INPUT')),
    true,
    'Custom workspace input must auto-focus on open',
  );
  await page.locator('.header .ws-picker input').fill('/tmp/canceled-ws');
  await page.locator('.header .ws-picker input').press('Escape');
  await page.waitForSelector('.header .ws-picker select', { timeout: 3000 });

  // Switch layout to Split & verify live-zone gets `.split`
  await page.locator('.header-right .seg').locator('button').nth(1).click();
  await page.waitForFunction(() => document.querySelector('.live-zone')?.classList.contains('split'), undefined, { timeout: 5000 });
  // Switch back to Stream
  await page.locator('.header-right .seg').locator('button').nth(0).click();
  await page.waitForFunction(() => !document.querySelector('.live-zone')?.classList.contains('split'), undefined, { timeout: 5000 });

  // --- 2. Provider Panel: add seat, handle Enter-commit live DOM focus (F-08), policy warning fix with confirmation, remove seat ---
  await page.locator('#concile-providers').click();
  await page.waitForSelector('.seat-cfg-card', { timeout: 4000 });
  // F-08: inline @handle Enter commit must restore focus to live DOM `.seat-handle-btn`
  await page.locator('.seat-cfg-card').first().locator('.seat-handle-btn').click();
  await page.waitForSelector('.seat-cfg-card .seat-handle-input', { timeout: 3000 });
  await page.locator('.seat-cfg-card .seat-handle-input').press('Enter');
  await page.waitForFunction(
    () => !document.querySelector('.seat-cfg-card .seat-handle-input') &&
      Boolean(document.activeElement?.classList.contains('seat-handle-btn')) &&
      document.activeElement?.isConnected,
    undefined,
    { timeout: 5000 },
  );

  const initialSeatCount = await page.locator('.seat-cfg-card').count();
  await page.locator('.add-seat-tile .btn').first().click();
  await page.waitForFunction((n) => document.querySelectorAll('.seat-cfg-card').length === n + 1, initialSeatCount, { timeout: 5000 });
  // Remove the newly added seat, then inspect the Codex policy.
  const added = page.locator('.seat-cfg-card').last();
  assert.equal(await added.locator('.seat-expand').getAttribute('aria-expanded'), 'true');
  await added.locator('.seat-details .icon-btn').click();
  await page.waitForFunction((n) => document.querySelectorAll('.seat-cfg-card').length === n, initialSeatCount, { timeout: 5000 });

  // Switch Codex to read-only and explicitly confirm the proposed access increase.
  const codex = page.locator('.seat-cfg-card.prov-codex');
  await codex.locator('.seat-expand').click();
  const codexAccSel = codex.locator('.seat-cfg-field').nth(3).locator('select');
  await codexAccSel.selectOption('read-only');
  const blocked = codex.locator('.seat-policy-warn');
  await blocked.locator('.btn-xs').click({ timeout: 5000 });
  const escalation = page.locator('dialog.confirm-dialog');
  assert.equal(await escalation.locator('.confirm-scope').textContent(), '@astra');
  await escalation.locator('button[value="cancel"]').click();
  await escalation.waitFor({ state: 'detached' });
  assert.equal(await codexAccSel.inputValue(), 'read-only');
  await blocked.locator('.btn-xs').click();
  await escalation.locator('button[value="confirm"]').click();
  await blocked.waitFor({ state: 'detached', timeout: 5000 });

  // Room runtime bar: Lean/Full MCP + Auto-Compact toggle
  const mcp = page.locator('.room-runtime-bar .seg').last().locator('button').nth(1);
  await mcp.click();
  await page.waitForFunction(
    () => Array.from(document.querySelectorAll('.room-runtime-bar .seg')).pop()?.querySelectorAll('button')[1]?.classList.contains('active'),
    undefined,
    { timeout: 4000 },
  );

  await page.locator('#concile-providers').click();

  // --- 3. Sidebar: F-06 Theme + Context Menu clamping (F-11d), F-05 unread click single-flight, Pin & Archive ---
  const row2 = page.locator(`.room-item[data-room-id="${rid2}"]`);
  await row2.hover();
  await row2.locator('.conv-menu-trigger').click();
  await page.waitForSelector('.ctx-menu', { timeout: 3000 });
  // F-06: Light mode `.ctx-menu` uses light background, NOT hardcoded dark `#1e1f22`
  const ctxBgLight = await page.locator('.ctx-menu').evaluate((el) => getComputedStyle(el).backgroundColor);
  assert.notEqual(ctxBgLight, 'rgb(30, 31, 34)', `.ctx-menu must not use hardcoded dark #1e1f22 in light mode, got ${ctxBgLight}`);
  // Expand Copy submenu and verify viewport clamping (F-11d)
  await page.locator('.ctx-menu .ctx-menu-item', { hasText: 'Copy' }).first().click();
  await page.waitForSelector('.ctx-submenu .ctx-menu-item', { timeout: 3000 });
  const ctxRect = await page.locator('.ctx-menu').evaluate((el) => {
    const r = el.getBoundingClientRect();
    return { right: r.right, bottom: r.bottom, vw: window.innerWidth, vh: window.innerHeight };
  });
  assert.ok(ctxRect.right <= ctxRect.vw && ctxRect.bottom <= ctxRect.vh, `Context menu overflowed viewport: ${JSON.stringify(ctxRect)}`);
  await page.locator('.ctx-submenu .ctx-menu-item', { hasText: 'Room ID' }).click();
  await page.waitForSelector('.concile-toast.visible', { timeout: 4000 });

  // F-06: Dark theme token switch via data-theme="dark"
  const darkBg = await page.evaluate(() => {
    document.documentElement.setAttribute('data-theme', 'dark');
    const bg = getComputedStyle(document.body).backgroundColor;
    document.documentElement.setAttribute('data-theme', 'light');
    return bg;
  });
  assert.equal(darkBg, 'rgb(20, 20, 24)', `Expected dark Matte body background rgb(20, 20, 24), got ${darkBg}`);

  // F-05: Mark room2 unread via context menu, click it -> single set_room_flags request clears unread & switches room
  await row2.hover();
  await row2.locator('.conv-menu-trigger').click();
  await page.waitForSelector('.ctx-menu', { timeout: 3000 });
  await page.locator('.ctx-menu .ctx-menu-item', { hasText: 'Mark unread' }).click();
  await page.waitForSelector(`.room-item[data-room-id="${rid2}"] .unread-dot`, { timeout: 5000 });
  const callIdxBeforeUnreadClick = toolCalls.length;
  await row2.click();
  await page.waitForFunction(
    (id) => {
      const el = document.querySelector(`.room-item[data-room-id="${id}"]`);
      return Boolean(el?.classList.contains('active') && !el.querySelector('.unread-dot'));
    },
    rid2,
    { timeout: 6000 },
  );
  const unreadClickCalls = toolCalls.slice(callIdxBeforeUnreadClick);
  assert.ok(
    unreadClickCalls.some((c) => c.name === 'concile_app_dispatch' && c.arguments?.action === 'set_room_flags' && c.arguments?.unread === false),
    `Expected set_room_flags(unread=false), got ${JSON.stringify(unreadClickCalls)}`,
  );
  assert.equal(
    unreadClickCalls.filter((c) => c.name === 'concile_app_state' && c.arguments?.room_id === rid2 && !c.arguments?.compact).length,
    0,
    `Unread click must not fire competing full concile_app_state fetch alongside set_room_flags: ${JSON.stringify(unreadClickCalls)}`,
  );
  // Switch back to rid1
  await page.locator(`.room-item[data-room-id="${rid1}"]`).click();
  await page.waitForFunction(
    (id) => document.querySelector(`.room-item[data-room-id="${id}"]`)?.classList.contains('active'),
    rid1,
    { timeout: 6000 },
  );

  // Pin room2 via hover button -> Pinned section appears
  await row2.hover();
  await row2.locator('.conv-act-btn[title="Pin"]').click();
  await page.waitForSelector('.sidebar-section-label', { timeout: 5000 });

  // Archive room2 via context menu -> Archive group appears
  const row2Pinned = page.locator(`.room-item[data-room-id="${rid2}"]`).first();
  await row2Pinned.hover();
  await row2Pinned.locator('.conv-menu-trigger').click();
  await page.locator('.ctx-menu .ctx-menu-item', { hasText: 'Archive' }).click();
  await page.waitForSelector('.archive-group .archive-toggle', { timeout: 5000 });
  await page.locator('.archive-group .archive-toggle').click();
  await page.waitForSelector(`.archive-group .room-item[data-room-id="${rid2}"]`, { timeout: 4000 });

  // --- 4. Slash Popup: open via chip, keyboard nav, native_ui_only blocked banner + close button ---
  const composer = page.locator('#concile-composer');
  await page.locator('.slash-chip').click();
  await page.waitForSelector('.slash-popup .slash-item', { timeout: 4000 });
  await composer.press('ArrowDown');
  await composer.press('Escape');
  await page.waitForFunction(() => getComputedStyle(document.querySelector('.slash-popup')).display === 'none', undefined, { timeout: 3000 });

  // Submit native_ui_only `/login` -> blocked with dismissible error banner
  await composer.fill('/login');
  await composer.press('Escape');
  await page.locator('.composer-actions .btn-primary').click();
  await page.waitForSelector('.banner.error .banner-close', { timeout: 4000 });
  await page.locator('.banner.error .banner-close').click();
  await page.waitForFunction(() => !document.querySelector('.banner.error'), undefined, { timeout: 3000 });

  // --- 5. Attachments upload (JSON with quotes & ampersand -> F-10 no double-escaping), delete ---
  await page.setInputFiles('input[type="file"]', uploadPath);
  await page.waitForSelector('.attachment-bar .attachment-chip', { timeout: 6000 });
  assert.ok((await page.locator('.attachment-name').textContent()).includes('sample.json'));
  const previewText = await page.locator('.attachment-preview').textContent();
  assert.ok(previewText.includes('{"name": "a & b"}'), `Expected unescaped JSON preview, got: ${previewText}`);
  assert.ok(!previewText.includes('&quot;') && !previewText.includes('&amp;'), `Double-escaped entity in preview: ${previewText}`);
  await page.locator('.attachment-del-btn').click();
  await page.waitForFunction(() => document.querySelectorAll('.attachment-chip').length === 0, undefined, { timeout: 5000 });

  // --- 6. Send prompt -> rich markdown table, file chip, image chip (zero <img>), thinking details, decision button ---
  await composer.fill('@neon Show summary');
  await page.locator('.composer-actions .btn-primary').click();
  await page.waitForSelector('.history-zone .msg-card .md-table-wrap table', { timeout: 8000 });
  assert.equal(await page.locator('.history-zone img').count(), 0, 'Remote image must never render <img>');
  assert.ok((await page.locator('.history-zone .md-file-chip').count()) >= 1);
  assert.ok((await page.locator('.history-zone .md-image-chip').count()) >= 1);

  // Lazy-load thinking details
  const thinkDet = page.locator('.history-zone .msg-card .thinking-box').last();
  await thinkDet.locator('summary').click();
  await page.waitForFunction(
    () => (document.querySelector('.history-zone .msg-card .thinking-content')?.textContent || '').includes('Checked schema'),
    undefined,
    { timeout: 3000 },
  );

  // Record Decision button creates `.pill.decision`
  await page.locator('.history-zone .msg-decision-btn').first().click();
  await page.waitForSelector('.history-zone .pill.decision', { timeout: 6000 });

  // --- 7. Rich seeded transcript: long-doc collapse/expand, partial checkpoint, telemetry pills, ScrollController jump-bottom ---
  signalAndWait('seed_rich_transcript', 'rich_seeded');
  await page.waitForSelector('.history-zone .user-msg.long-doc .expand-doc-btn', { timeout: 8000 });
  assert.ok((await page.locator('.history-zone .msg-card.partial-checkpoint').count()) >= 1);
  assert.ok((await page.locator('.history-zone .telemetry-pill').count()) >= 3);

  const expandBtn = page.locator('.history-zone .user-msg.long-doc .expand-doc-btn').first();
  await expandBtn.click();
  assert.equal(
    await page.locator('.history-zone .user-msg.long-doc .user-msg-body-wrap').first().evaluate((el) => el.classList.contains('collapsed')),
    false,
  );

  // Scroll up -> jump-bottom-btn appears -> click returns to bottom
  await page.evaluate(() => {
    const c = document.querySelector('.canvas');
    c.scrollTop = 0;
    c.dispatchEvent(new Event('scroll'));
  });
  await page.waitForFunction(
    () => getComputedStyle(document.querySelector('.jump-bottom-btn')).display !== 'none',
    undefined,
    { timeout: 4000 },
  );
  await page.locator('.jump-bottom-btn').click();
  await page.waitForFunction(() => {
    const c = document.querySelector('.canvas');
    return c.scrollHeight - c.scrollTop - c.clientHeight < 40;
  }, undefined, { timeout: 4000 });

  // --- 8. Interactive Banners: approval, multi-question user_input (F-11c), F-02 alert coexistence, rewind, workflow ---
  signalAndWait('seed_banners', 'banners_seeded');
  await page.waitForSelector('.banner.interaction.approval', { timeout: 8000 });
  await page.waitForSelector('.banner.interaction.user-input', { timeout: 5000 });
  await page.waitForSelector('.banner.interaction.rewind', { timeout: 5000 });
  await page.waitForSelector('.workflow-strip .workflow-pill', { timeout: 5000 });

  // Git unverified -> "Rewind chat & files" button MUST be disabled
  const rewindFilesBtn = page.locator('.banner.interaction.rewind .btn-danger');
  assert.equal(await rewindFilesBtn.isDisabled(), true, 'Unverified git baseline must disable file rewind');

  // Resolve approval banner
  await page.locator('.banner.interaction.approval .btn.primary').click();
  await page.waitForFunction(() => !document.querySelector('.banner.interaction.approval'), undefined, { timeout: 6000 });

  const formBanner = key => page.locator('.banner.interaction.user-input').filter({hasText: 'Fixture decision ' + key});
  const consent = formBanner('explicit');
  assert.equal(await consent.locator('.btn.primary').isEnabled(), true, 'A fieldless MCP form must offer an explicit decision');
  for (const key of ['missing', 'incomplete', 'unsupported', 'restricted']) {
    const invalid = formBanner(key);
    assert.equal(await invalid.locator('.btn.primary').isDisabled(), true, key);
    await invalid.locator('.recovery-actions .btn').last().click();
    await invalid.waitFor({state:'detached'});
  }
  assert.equal(await consent.count(), 1, 'No implicit approval on another dialog action');
  await consent.locator('.btn.primary').click();
  await consent.waitFor({state:'detached', timeout:6000});

  // Multi-question user_input (F-11c): whitespace-only input is rejected; Enter submits trimmed answers
  await page.locator('.banner.interaction.user-input select.interaction-input').selectOption('Canary');
  const q2Input = page.locator('.banner.interaction.user-input input.interaction-input');
  await q2Input.fill('   ');
  await q2Input.press('Enter');
  // Banner must STILL be present because whitespace-only required answer failed validation
  await page.waitForTimeout(150);
  assert.equal(await page.locator('.banner.interaction.user-input').count(), 1, 'Whitespace-only answer must not submit');
  // Now enter valid text and press Enter to submit multi-field form cleanly
  await q2Input.fill('  Ship v2  ');
  await q2Input.press('Enter');
  await page.waitForFunction(() => !document.querySelector('.banner.interaction.user-input'), undefined, { timeout: 6000 });

  // Cancel rewind banner
  await page.locator('.banner.interaction.rewind .recovery-actions .btn').last().click();
  await page.waitForFunction(() => !document.querySelector('.banner.interaction.rewind'), undefined, { timeout: 6000 });

  assert.equal(pageErrors.length, 0, `Unhandled page errors: ${pageErrors.join('; ')}`);
  await browser.close();
  console.log('COMPREHENSIVE_UX_E2E_OK');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
""",
            encoding="utf-8",
        )

        proc = subprocess.run(
            [NODE_BIN, str(driver_path), pw_path, start_url, str(ctrl_dir), str(upload_file), rid1, rid2],
            capture_output=True,
            text=True,
            timeout=120,
        )
        stop_ctrl.set()
        ctrl_thread.join(timeout=2)
        if proc.returncode != 0 and ("Executable doesn't exist" in proc.stderr or "Cannot find module" in proc.stderr):
            pytest.skip(f"Chromium binary unavailable: {proc.stderr[:200]}")
        assert proc.returncode == 0, f"Comprehensive UX E2E failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        assert "COMPREHENSIVE_UX_E2E_OK" in proc.stdout
        assert decisions["explicit"]["response"]["decision"] == "submit"
        assert decisions["explicit"]["response"]["answers"] == {}
        for key in ("missing", "incomplete", "unsupported", "restricted"):
            assert decisions[key]["response"]["decision"] == "cancel"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
        orch.close()
        log.close()


# ===========================================================================
# Layer 4: Behavioral & Runtime Regression Tests for Fixed Audit Findings
# ===========================================================================


def test_regression_f01_worktree_enable_unblocked_when_worktrees_disabled() -> None:
    seats = [{"handle": "neon", "provider": "antigravity", "enabled": True}]
    catalog = build_capability_catalog(locale="en", seat_configs=seats, worktrees_enabled=False)
    wt_entry = next(e for e in catalog if e["name"] == "worktree")

    # Backend MUST allow control subcommands (`enable`, `disable`, `status`) even when disabled,
    # while STILL blocking non-control subcommands (`create`, `diff`).
    for sub in ("enable", "disable", "status"):
        parsed = parse_slash_command(f"/worktree {sub}")
        assert parsed is not None
        assert validate_slash_dispatch(parsed, seats, worktrees_enabled=False, catalog=catalog) is not None
    parsed_create = parse_slash_command("/worktree create")
    assert parsed_create is not None
    with pytest.raises(ValueError):
        validate_slash_dispatch(parsed_create, seats, worktrees_enabled=False, catalog=catalog)

    # UI `getSlashBlockedMessage` MUST mirror backend exactly for both insert & submit.
    script = f"""
import esbuild from 'esbuild';
import assert from 'node:assert/strict';

const combined = await esbuild.build({{
  stdin: {{
    contents: `
      import {{ S, D, store }} from './src/state';
      import {{ getSlashBlockedMessage }} from './src/slash_popup';
      export {{ S, D, store, getSlashBlockedMessage }};
    `,
    resolveDir: process.cwd(),
    loader: 'ts',
  }},
  bundle: true,
  format: 'esm',
  platform: 'node',
  write: false,
}});
const ui = await import('data:text/javascript;base64,' + Buffer.from(combined.outputFiles[0].text).toString('base64'));
ui.store.set({{ currentRoom: {{ room_id: 'r1', seat_configs: {json.dumps(seats)} }} }});
const entry = {json.dumps(wt_entry)};
ui.D.elComposerTa = {{ value: '/worktree' }};
assert.equal(ui.getSlashBlockedMessage(entry, 'insert'), null, 'Insert of /worktree must be allowed');
for (const cmd of ['/worktree', '/worktree status', '/worktree enable', '/worktree disable']) {{
  ui.D.elComposerTa = {{ value: cmd }};
  assert.equal(ui.getSlashBlockedMessage(entry, 'submit'), null, `Expected ${{cmd}} allowed`);
}}
ui.D.elComposerTa = {{ value: '/worktree create' }};
assert.ok(ui.getSlashBlockedMessage(entry, 'submit'), 'Expected /worktree create blocked when disabled');
"""
    proc = _run_node_esm(script)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"


def test_regression_f02_defer_panel_refresh_does_not_drop_on_button_focus() -> None:
    script = r"""
import esbuild from 'esbuild';
import assert from 'node:assert/strict';

const built = await esbuild.build({
  entryPoints: ['./src/utils.ts'],
  bundle: true,
  format: 'esm',
  platform: 'node',
  write: false,
});
const { deferPanelRefreshOnBlur } = await import(
  'data:text/javascript;base64,' + Buffer.from(built.outputFiles[0].text).toString('base64')
);

const listeners = new Map();
const inputEl = {
  tagName: 'INPUT',
  dataset: {},
  addEventListener(ev, fn) { listeners.set(ev, fn); },
};
const inputEl2 = { tagName: 'INPUT', dataset: {}, addEventListener() {} };
const buttonEl = { tagName: 'BUTTON', dataset: {} };
const container = { contains(el) { return el === inputEl || el === inputEl2 || el === buttonEl; } };

globalThis.document = { activeElement: inputEl };
globalThis.window = { setTimeout: (fn) => { fn(); return 1; } };

let refreshed = 0;
assert.equal(deferPanelRefreshOnBlur(container, () => { refreshed++; }), true);

// Focus moves from INPUT to another editable INPUT inside same container -> stays deferred
globalThis.document.activeElement = inputEl2;
listeners.get('blur')({ relatedTarget: inputEl2 });
assert.equal(refreshed, 0, 'Moving between editable inputs inside container must keep refresh deferred');

// Focus moves from INPUT to non-editable BUTTON inside same container -> executes deferred refresh
globalThis.document.activeElement = inputEl;
inputEl.dataset = {};
assert.equal(deferPanelRefreshOnBlur(container, () => { refreshed++; }), true);
globalThis.document.activeElement = buttonEl;
listeners.get('blur')({ relatedTarget: buttonEl });
assert.equal(refreshed, 1, 'Deferred refresh MUST execute instead of being dropped when focus lands on a non-editable BUTTON');
"""
    proc = _run_node_esm(script)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"


def test_regression_f03_stop_state_must_be_room_scoped() -> None:
    state_src = (UI_SRC_DIR / "state.ts").read_text(encoding="utf-8")
    composer_src = (UI_SRC_DIR / "composer.ts").read_text(encoding="utf-8")
    actions_src = (UI_SRC_DIR / "actions.ts").read_text(encoding="utf-8")
    assert "stopRequestedAt" not in composer_src
    assert "stopRequestedAt" not in state_src
    assert "stopRequestedAt" not in actions_src
    assert "S.stoppingRooms.has(ST.currentRoom.room_id)" in composer_src


def test_regression_f04_dispatch_must_not_override_newer_desired_room() -> None:
    script = r"""
import esbuild from 'esbuild';
import assert from 'node:assert/strict';

const combined = await esbuild.build({
  stdin: {
    contents: `
      import { S, H, ST, store } from './src/state';
      import { dispatch } from './src/actions';
      export { S, H, ST, store, dispatch };
    `,
    resolveDir: process.cwd(),
    loader: 'ts',
  },
  bundle: true,
  format: 'esm',
  platform: 'node',
  write: false,
});
const ui = await import('data:text/javascript;base64,' + Buffer.from(combined.outputFiles[0].text).toString('base64'));
ui.S.transportMode = 'http';
ui.S.sessionProof = 'test-proof';
ui.store.set({ currentRoom: { room_id: 'roomB', title: 'B', seat_configs: [] } });
ui.S.desiredRoomId = 'roomB';
ui.S.rooms = [{ room_id: 'roomA' }, { room_id: 'roomB' }];
ui.H.updateSidebar = () => {};
ui.H.schedulePoll = () => {};
globalThis.fetch = async () => ({
  ok: true,
  status: 200,
  async json() {
    return {
      structuredContent: {
        room: { room_id: 'roomA', title: 'A', seat_configs: [] },
        rooms: [{ room_id: 'roomA' }, { room_id: 'roomB' }],
      },
    };
  },
});
// Dispatch a non-navigation room-scoped action (e.g. send_prompt) for roomA while user is already in roomB.
await ui.dispatch({ action: 'send_prompt', room_id: 'roomA', prompt: 'hi' });
assert.equal(ui.S.desiredRoomId, 'roomB', 'Stale roomA dispatch must not overwrite desiredRoomId');
assert.equal(ui.ST.currentRoom.room_id, 'roomB', 'Stale roomA dispatch must not yank currentRoom back to roomA');
"""
    proc = _run_node_esm(script)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"


def test_regression_f05_unread_room_click_avoids_duplicate_fetch_race() -> None:
    sidebar_src = (UI_SRC_DIR / "sidebar.ts").read_text(encoding="utf-8")
    start = sidebar_src.index("if (r.unread) {")
    end = sidebar_src.index("return;", start)
    unread_block = sidebar_src[start:end]
    assert "H.switchRoom(" not in unread_block
    assert "H.markSwitchingRoom(" in unread_block


def test_regression_f06_dark_mode_tokens_and_light_context_menu_consistency() -> None:
    css = (UI_SRC_DIR / "styles.css").read_text(encoding="utf-8")
    assert '[data-theme="dark"]' in css
    assert "prefers-color-scheme: dark" in css
    ctx_block = css[css.index(".ctx-menu {") : css.index("}", css.index(".ctx-menu {"))]
    assert "#1e1f22" not in ctx_block


def test_regression_f07_custom_workspace_editor_lifecycle_and_header_blur_guard() -> None:
    actions_src = (UI_SRC_DIR / "actions.ts").read_text(encoding="utf-8")
    header_src = (UI_SRC_DIR / "header.ts").read_text(encoding="utf-8")
    assert "S.customWsEditing = false" in actions_src
    assert "deferPanelRefreshOnBlur(D.elHeader" in actions_src[actions_src.index("export function applySnapshot") : actions_src.index("export async function fetchCatalog")]
    ws_block = header_src[header_src.index("if (S.customWsEditing)") : header_src.index("} else {", header_src.index("if (S.customWsEditing)"))]
    assert "Escape" in ws_block
    assert ".focus()" in ws_block


def test_regression_f08_seat_handle_enter_commit_focuses_live_dom() -> None:
    pp_src = (UI_SRC_DIR / "provider_panel.ts").read_text(encoding="utf-8")
    assert "pbar.children[i]?.querySelector('.seat-handle-btn')" not in pp_src
    assert "D.elProviderSlot.querySelectorAll('.seat-cfg-card')[i]" in pp_src


def test_regression_f09_live_steer_capability_matches_adapter_support(tmp_path: Path) -> None:
    # Backend: opencode is an AcpAdapter whose default `supports_mid_turn_steering` is False.
    log = EventLog(db_path=tmp_path / "steer_cap.db")
    orch = ConcileOrchestrator(event_log=log)
    try:
        room = log.create_room(
            title="Steer Cap",
            seat_configs=[{"handle": "oc", "label": "OpenCode", "provider": "opencode", "model": "m1", "effort": "medium", "access_mode": "full-access", "enabled": True}],
        )
        cat = orch.catalog.slash_catalog(room, "", "en", discover=False)
        steer = next(e for e in cat if e["name"] == "steer")
        assert steer["seat_capabilities"]["oc"]["available"] is False
    finally:
        orch.close()
        log.close()

    # UI `seatSupportsLiveSteer` MUST respect catalog `seat_capabilities`, never a hardcoded 6-provider list.
    script = r"""
import esbuild from 'esbuild';
import assert from 'node:assert/strict';

const combined = await esbuild.build({
  stdin: {
    contents: `
      import { S } from './src/state';
      import { seatSupportsLiveSteer } from './src/utils';
      export { S, seatSupportsLiveSteer };
    `,
    resolveDir: process.cwd(),
    loader: 'ts',
  },
  bundle: true,
  format: 'esm',
  platform: 'node',
  write: false,
});
const ui = await import('data:text/javascript;base64,' + Buffer.from(combined.outputFiles[0].text).toString('base64'));
ui.S.slashCommands = [{
  name: 'steer',
  seat_capabilities: {
    oc: { available: false, mode: 'unavailable' },
    astra: { available: true, mode: 'native' },
  },
}];
assert.equal(ui.seatSupportsLiveSteer('oc', 'opencode'), false);
assert.equal(ui.seatSupportsLiveSteer('astra', 'codex'), true);
// Fallback when catalog not yet loaded: opencode defaults false, codex/pi default true.
ui.S.slashCommands = [];
assert.equal(ui.seatSupportsLiveSteer('oc', 'opencode'), false);
assert.equal(ui.seatSupportsLiveSteer('astra', 'codex'), true);
"""
    proc = _run_node_esm(script)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"


def test_regression_f10_attachment_preview_no_double_escaping() -> None:
    preview = sanitize_preview_text('{"name": "a & b", "tag": "<ok>"}')
    script = f"""
import esbuild from 'esbuild';
import assert from 'node:assert/strict';

const built = await esbuild.build({{
  entryPoints: ['./src/utils.ts'],
  bundle: true,
  format: 'esm',
  platform: 'node',
  write: false,
}});
const {{ decodeHtmlEntities }} = await import('data:text/javascript;base64,' + Buffer.from(built.outputFiles[0].text).toString('base64'));
const decoded = decodeHtmlEntities({json.dumps(preview)});
assert.equal(decoded, '{{"name": "a & b", "tag": "<ok>"}}');
"""
    proc = _run_node_esm(script)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"


def test_regression_f11_keyboard_ime_form_menu_a11y_and_parser_drifts() -> None:
    shell_src = (UI_SRC_DIR / "shell.ts").read_text(encoding="utf-8")
    banners_src = (UI_SRC_DIR / "banners.ts").read_text(encoding="utf-8")
    sidebar_src = (UI_SRC_DIR / "sidebar.ts").read_text(encoding="utf-8")
    css_src = (UI_SRC_DIR / "styles.css").read_text(encoding="utf-8")

    # F-11a,b,c,d structural invariants
    assert "D.elCanvas.tabIndex" in shell_src
    slash_key_block = shell_src[shell_src.index("if (S.slashPopupOpen") : shell_src.index("if (e.key === 'Enter' && !e.shiftKey && !e.isComposing")]
    assert "isComposing" in slash_key_block
    assert "submitBtn.type = 'submit'" in banners_src
    assert ":focus-within" in css_src
    assert "item.tabIndex" in sidebar_src

    # Runtime checks: F-11a ScrollController no-overflow wheel + F-11e `/plan on @astra`
    script = r"""
import esbuild from 'esbuild';
import assert from 'node:assert/strict';

const combined = await esbuild.build({
  stdin: {
    contents: `
      import { detectActiveSlash } from './src/utils';
      import { ScrollController } from './src/scroll';
      export { detectActiveSlash, ScrollController };
    `,
    resolveDir: process.cwd(),
    loader: 'ts',
  },
  bundle: true,
  format: 'esm',
  platform: 'node',
  write: false,
});
const ui = await import('data:text/javascript;base64,' + Buffer.from(combined.outputFiles[0].text).toString('base64'));

// F-11e(iv): `/plan on @astra` and `/plan off @astra`
assert.deepEqual(ui.detectActiveSlash('/plan on @astra'), { cmd: 'plan', sub: 'on' });
assert.deepEqual(ui.detectActiveSlash('/plan off @astra'), { cmd: 'plan', sub: 'off' });

// F-11a: Wheel-up on a non-overflowing canvas MUST NOT disengage followingEnd
const handlers = new Map();
const fakeCanvas = {
  scrollHeight: 500,
  clientHeight: 500,
  scrollTop: 0,
  addEventListener(ev, fn) { handlers.set(ev, fn); },
};
const fakeContent = {};
const fakeJumpBtn = { style: { display: 'none' }, classList: { toggle() {} }, addEventListener() {} };
globalThis.window = { requestAnimationFrame: (fn) => { fn(); return 1; }, cancelAnimationFrame() {} };
const sc = new ui.ScrollController(fakeCanvas, fakeContent, fakeJumpBtn);
assert.equal(sc.isFollowing(), true);
handlers.get('wheel')({ deltaY: -40 });
assert.equal(sc.isFollowing(), true, 'Wheel-up without vertical overflow must keep followingEnd=true');
// With actual overflow, wheel-up MUST disengage followingEnd
fakeCanvas.scrollHeight = 1400;
fakeCanvas.scrollTop = 900;
handlers.get('wheel')({ deltaY: -40 });
assert.equal(sc.isFollowing(), false, 'Wheel-up with vertical overflow must disengage followingEnd');
"""
    proc = _run_node_esm(script)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"


def test_regression_f13_f14_streaming_perf_and_markdown_consistency() -> None:
    composer_src = (UI_SRC_DIR / "composer.ts").read_text(encoding="utf-8")
    upd_actions = composer_src[composer_src.index("export function updateComposerActions") :]
    assert upd_actions.index("if (key === S.lastActionKey) return;") < upd_actions.find("syncAutopilotPauseCards")

    # F-14 runtime check: StreamingMarkdownView keeps consistent structured mode when a heading arrives mid-stream
    script = r"""
import esbuild from 'esbuild';
import assert from 'node:assert/strict';
import { createKatexMathmlOnlyPlugin } from './build.mjs';

const built = await esbuild.build({
  entryPoints: ['./src/markdown.ts'],
  bundle: true,
  format: 'esm',
  platform: 'node',
  plugins: [createKatexMathmlOnlyPlugin()],
  write: false,
});
const md = await import('data:text/javascript;base64,' + Buffer.from(built.outputFiles[0].text).toString('base64'));

function makeNode(tag) {
  return {
    tagName: tag, className: '', innerHTML: '', children: [],
    append(...els) { this.children.push(...els); },
    appendChild(el) { this.children.push(el); return el; },
  };
}
globalThis.document = { createElement: (tag) => makeNode(tag) };

const view = new md.StreamingMarkdownView();
// Chunk 1: plain text (chat mode -> <br> on single newline)
view.update('First line\nSecond line\n\nThird line');
// Chunk 2: later introduces a Markdown heading -> switches to structured doc mode and re-renders frozen prefix cleanly
const full = 'First line\nSecond line\n\n## Heading\nFourth line\nFifth line';
view.update(full);
const streamedHtml = view.el.children.map((c) => c.innerHTML).join('');
const finalHtml = md.renderMarkdownHtml(full);
assert.equal(streamedHtml, finalHtml, 'Streamed HTML must match final committed HTML without mixed breaks modes');
"""
    proc = _run_node_esm(script)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"


def test_regression_missed3_per_seat_stop_error_restores_clean_status() -> None:
    live_src = (UI_SRC_DIR / "live_zone.ts").read_text(encoding="utf-8")
    assert "localizedSeatStatus(refs.lastStatus || st.status)" not in live_src
    assert "refs.lastRawStatus" in live_src
