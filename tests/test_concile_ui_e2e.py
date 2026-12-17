"""End-to-End UI/UX test suite for Concile's built web app, HTTP bridge, and live browser flows.

Runs in three progressive layers:
1. Always-on real HTTP bridge + built `ui/dist/concile.html` E2E test (pure Python 3.9+ stdlib).
2. Always-on (when Node.js is available) KaTeX MathML-only stretchy parity check against `ui/build.mjs`.
3. Real headless Chromium End-to-End UI/UX test driving the live built UI against an isolated
   ephemeral `ConcileServer` (runs automatically when Playwright + Chromium are available; skips
   cleanly only when a browser binary is absent on minimal CI runners).

NEVER touches `~/.concile`: all tests use isolated `tmp_path` SQLite DBs and ephemeral `127.0.0.1` ports.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import concile_server
from concile.event_log import EventLog
from concile.http_transport import make_http_server
from concile.orchestrator import ConcileOrchestrator

DIST_HTML = REPO_ROOT / "ui" / "dist" / "concile.html"
NODE_BIN = shutil.which("node")


def _find_playwright_module_path() -> Optional[str]:
    """Locate a Node.js `playwright` installation if available on the host."""
    if not NODE_BIN:
        return None
    candidates = [
        os.environ.get("CONCILE_PLAYWRIGHT_PATH", ""),
        "/opt/homebrew/lib/node_modules/playwright",
        "/usr/local/lib/node_modules/playwright",
        str(REPO_ROOT / "ui" / "node_modules" / "playwright"),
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


def _start_isolated_http_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Tuple[Any, ConcileOrchestrator, EventLog, Any, threading.Thread, str]:
    """Spin up an isolated ConcileServer + ThreadingHTTPServer serving the REAL built `ui/dist/concile.html`."""
    assert DIST_HTML.is_file(), f"Built UI bundle missing: {DIST_HTML}"
    monkeypatch.setenv("CONCILE_APP_HTML", str(DIST_HTML))
    monkeypatch.setenv("CONCILE_LANG", "en")

    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir(exist_ok=True)

    log = EventLog(db_path=tmp_path / "concile_e2e.db")
    orch = ConcileOrchestrator(event_log=log)
    srv = concile_server.ConcileServer(orch)

    # Stub deterministic, fast catalog so tests never spawn external provider CLIs or hit the network.
    fake_catalog = {
        "providers": {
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
                    {"id": "read-only", "label": "Plan (Read-Only)"},
                    {"id": "workspace-edit", "label": "Accept Edits"},
                    {"id": "turbo", "label": "Turbo Mode"},
                ],
            },
            "codex": {
                "label": "ChatGPT / Codex",
                "available": True,
                "models": [
                    {"id": "gpt-6.2-astra", "displayName": "GPT-6.2-Astra", "defaultEffort": "medium", "efforts": ["low", "medium", "high", "xhigh"]},
                    {"id": "gpt-5.4-codex", "displayName": "GPT-5.4-Codex", "defaultEffort": "high", "efforts": ["low", "medium", "high"]},
                ],
                "defaultEffort": "medium",
                "defaultEfforts": ["low", "medium", "high", "xhigh"],
                "accessModes": [
                    {"id": "read-only", "label": "Read-Only"},
                    {"id": "workspace-edit", "label": "Workspace Write"},
                    {"id": "full-access", "label": "Full Access"},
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
                    {"id": "read-only", "label": "Read-Only"},
                    {"id": "full-access", "label": "Full Access"},
                ],
            },
            "hermes": {
                "label": "Hermes Agent",
                "available": True,
                "models": [{"id": "default", "displayName": "Profile Default", "profile": "default"}],
                "profiles": ["default"],
                "accessModes": [{"id": "full-access", "label": "Full Access (Yolo)"}],
            },
            "opencode": {"label": "OpenCode (ACP)", "available": False, "models": [], "accessModes": [{"id": "full-access", "label": "Full Access"}]},
            "pi": {"label": "Pi Coding Agent (RPC)", "available": False, "models": [], "accessModes": [{"id": "full-access", "label": "Full Access"}]},
            "acp": {"label": "ACP Agent", "available": False, "models": [], "accessModes": [{"id": "full-access", "label": "Full Access"}]},
            "hermes_acp": {"label": "Hermes (ACP)", "available": False, "models": [], "accessModes": [{"id": "full-access", "label": "Full Access"}]},
        },
        "workspaces": [str(ws_dir)],
        "catalogRevision": "e2e-rev-1",
    }
    from concile.slash_commands import get_slash_commands

    monkeypatch.setattr(
        orch,
        "get_catalog",
        lambda force_refresh=False, room_id=None, locale=None: {
            **fake_catalog,
            "locale": locale or "en",
            "slashCommands": get_slash_commands(locale=locale or "en"),
        },
    )

    httpd = make_http_server(srv, host="127.0.0.1", port=0)
    bound_port = int(httpd.server_address[1])
    thread = threading.Thread(
        target=httpd.serve_forever,
        kwargs={"poll_interval": 0.1},
        daemon=True,
    )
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
    return srv, orch, log, httpd, thread, base


def _http_call_tool(base: str, cookie: str, proof: str, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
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


def test_http_ui_e2e_real_bundle_and_full_api_flows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Layer 1 (always-on CI): Real built UI bundle + HTTP auth + /btw + Autopilot pause/resume + locale E2E."""
    srv, orch, log, httpd, thread, base = _start_isolated_http_server(tmp_path, monkeypatch)
    ws_dir = tmp_path / "workspace"
    try:
        # 1. Verify built UI bundle delivery, budget (<400 KiB), security headers, and zero host path leaks.
        with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
            html_bytes = resp.read()
            csp = resp.headers.get("Content-Security-Policy", "")
        budget = json.loads((Path(__file__).resolve().parents[1] / "ui" / "budget.json").read_text())["maxBundleBytes"]
        assert len(html_bytes) < budget, f"Bundle exceeded budget: {len(html_bytes)} bytes"
        html_text = html_bytes.decode("utf-8")
        assert "<!doctype html>" in html_text.lower()
        assert "/Users/" not in html_text
        assert "default-src" in csp or "script-src" in csp

        # 2. Mint single-use capability & establish authenticated HTTP session.
        cap = srv.session_manager.mint_capability()["capability"]
        ex_req = urllib.request.Request(
            f"{base}/api/session/exchange",
            data=json.dumps({"capability": cap}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Origin": base},
            method="POST",
        )
        with urllib.request.urlopen(ex_req, timeout=5) as resp:
            cookie = (resp.headers.get("Set-Cookie") or "").split(";", 1)[0]
            proof = json.loads(resp.read().decode("utf-8"))["session_proof"]

        # Replaying single-use capability must fail (401/403).
        replay_req = urllib.request.Request(
            f"{base}/api/session/exchange",
            data=json.dumps({"capability": cap}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Origin": base},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as replay_err:
            urllib.request.urlopen(replay_req, timeout=5)
        assert replay_err.value.code in (401, 403)

        # 3. Create room with Autopilot enabled & deterministic providers.
        agy_calls: List[str] = []
        codex_calls: List[str] = []
        mode_flag = {"phase": "stagnate"}

        def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
            agy_calls.append(prompt)
            return {
                "response": 'Neon done.\n[CONCILE_STATUS status=done reason="ready"]',
                "thread_id": "agy-e2e-1",
                "transport": "agy_mock",
                "model": "gemini-4-neon",
            }

        def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
            codex_calls.append(prompt)
            if "/btw" in prompt or "SIDE QUESTION" in prompt:
                return {
                    "response": "Side answer on @neon without disrupting work.",
                    "thread_id": "codex-e2e-1",
                    "transport": "codex_mock",
                    "model": "gpt-6.2-astra",
                }
            if mode_flag["phase"] == "stagnate":
                return {
                    "response": 'Waiting.\n[CONCILE_STATUS status=continue reason="thinking"]',
                    "thread_id": "codex-e2e-1",
                    "transport": "codex_mock",
                    "model": "gpt-6.2-astra",
                }
            (ws_dir / "delivered.txt").write_text("done\n", encoding="utf-8")
            return {
                "response": 'Delivered artifact.\n[CONCILE_STATUS status=done reason="verified"]',
                "thread_id": "codex-e2e-1",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
            }

        monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy)
        monkeypatch.setattr(orch.agy, "run_turn", fake_agy)
        monkeypatch.setattr(orch.codex, "run_turn", fake_codex)

        created = _http_call_tool(base, cookie, proof, "concile_app_dispatch", {
            "action": "create_room",
            "title": "E2E API Room",
            "workspace": str(ws_dir),
            "layout": "stream",
        })
        room_id = created["structuredContent"]["room"]["room_id"]
        _http_call_tool(base, cookie, proof, "concile_app_dispatch", {
            "action": "update_seats",
            "room_id": room_id,
            "seat_configs": [
                {"handle": "neon", "label": "Gemini 4 Neon", "provider": "antigravity", "model": "gemini-4-neon", "effort": "medium", "access_mode": "turbo", "enabled": True},
                {"handle": "astra", "label": "GPT-6.2-Astra", "provider": "codex", "model": "gpt-6.2-astra", "effort": "medium", "access_mode": "full-access", "enabled": True},
            ],
        })
        _http_call_tool(base, cookie, proof, "concile_app_dispatch", {
            "action": "update_room",
            "room_id": room_id,
            "auto_mode": "complete",
            "auto_max_rounds": 5,
        })

        # 4. Verify `/btw` leading-mention scoping + reply `slash="btw"` metadata over HTTP.
        _http_call_tool(base, cookie, proof, "concile_app_dispatch", {
            "action": "send",
            "room_id": room_id,
            "prompt": "@astra /btw What did @neon decide?",
        })
        deadline = time.time() + 10.0
        while time.time() < deadline:
            st = _http_call_tool(base, cookie, proof, "concile_app_state", {"room_id": room_id})["structuredContent"]
            if not st.get("active_runs") and any(e["author_seat"] == "astra" for e in st["events"]):
                break
            time.sleep(0.05)
        else:
            raise AssertionError("Timed out waiting for /btw reply")
        assert len(agy_calls) == 0
        assert len(codex_calls) == 1
        astra_evs = [e for e in st["events"] if e["author_seat"] == "astra"]
        assert astra_evs[-1]["metadata"].get("slash") == "btw"

        # 5. Trigger Autopilot stagnation stop, verify pause metadata, then resume to quorum_done.
        _http_call_tool(base, cookie, proof, "concile_app_dispatch", {
            "action": "send",
            "room_id": room_id,
            "prompt": "@astra Start multi-round task",
        })
        deadline = time.time() + 10.0
        pause_ev = None
        while time.time() < deadline:
            st = _http_call_tool(base, cookie, proof, "concile_app_state", {"room_id": room_id})["structuredContent"]
            pauses = [
                e for e in st["events"]
                if e["kind"] == "system_note" and e["metadata"].get("autopilot_event") == "stop_andon"
            ]
            if pauses and not st.get("active_runs"):
                pause_ev = pauses[-1]
                break
            time.sleep(0.05)
        assert pause_ev is not None
        assert pause_ev["metadata"]["reason_code"] == "stagnation"
        assert pause_ev["metadata"]["resumable"] is True
        assert pause_ev["metadata"]["auto_mode"] == "complete"

        mode_flag["phase"] = "finish"
        _http_call_tool(base, cookie, proof, "concile_app_dispatch", {
            "action": "send",
            "room_id": room_id,
            "prompt": "Continue cleanly from the last completed step and execute the remaining tasks.",
        })
        deadline = time.time() + 10.0
        done_ev = None
        while time.time() < deadline:
            st = _http_call_tool(base, cookie, proof, "concile_app_state", {"room_id": room_id})["structuredContent"]
            dones = [
                e for e in st["events"]
                if e["kind"] == "system_note" and e["metadata"].get("autopilot_event") == "stop_done"
            ]
            if dones and not st.get("active_runs"):
                done_ev = dones[-1]
                break
            time.sleep(0.05)
        assert done_ev is not None
        assert done_ev["metadata"]["reason_code"] == "quorum_done"

        # 6. Verify locale persistence across EN -> DE -> zh-TW -> EN.
        for loc in ("de", "zh-TW", "en"):
            res = _http_call_tool(base, cookie, proof, "concile_app_dispatch", {"action": "set_locale", "locale": loc})
            assert res["structuredContent"]["locale"] == loc
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
        orch.close()
        log.close()


def test_katex_mathml_stretchy_parity_in_built_bundle() -> None:
    """Layer 2: Verify `ui/build.mjs` MathML-only KaTeX strip renders stretchy/accent/cancel formulas cleanly."""
    esbuild_dir = REPO_ROOT / "ui" / "node_modules" / "esbuild"
    if not (NODE_BIN and esbuild_dir.exists()):
        pytest.skip("Node.js or ui/node_modules/esbuild unavailable")
    script = r"""
import esbuild from 'esbuild';
import assert from 'node:assert/strict';
import path from 'node:path';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const katexPkg = path.dirname(require.resolve('katex/package.json'));
const katexEsm = path.join(katexPkg, 'dist', 'katex.mjs');
const katexReal = (await import(katexEsm)).default;

// Build markdown.ts with the exact same MathML-only stretchy strip used by ui/build.mjs
const built = await esbuild.build({
  entryPoints: ['./src/markdown.ts'],
  bundle: true,
  format: 'esm',
  platform: 'node',
  write: false,
  plugins: [{
    name: 'katex-mathml-only-test',
    setup(build) {
      build.onLoad({ filter: /[/\\]katex[/\\]dist[/\\]katex\.mjs$/ }, async (args) => {
        const fs = await import('node:fs');
        const src = fs.readFileSync(args.path, 'utf8');
        const replaced = src
          .replace(/var stretchySvg = function stretchySvg\([\s\S]*?\n\};\n/, 'var stretchySvg = function() { return null; };\n')
          .replace(/var stretchyEnclose = function stretchyEnclose\([\s\S]*?\n\};\n/, 'var stretchyEnclose = function() { return null; };\n');
        return { contents: replaced, loader: 'js' };
      });
    },
  }],
});
const modUrl = 'data:text/javascript;base64,' + Buffer.from(built.outputFiles[0].text).toString('base64');
const { renderMarkdownHtml } = await import(modUrl);

const formulas = [
  '\\overrightarrow{AB}',
  '\\overleftarrow{CD}',
  '\\underbrace{a + b + c}_{n}',
  '\\overbrace{x_1 + \\dots + x_k}^{k}',
  '\\widehat{xyz}',
  '\\widetilde{f(x)}',
  '\\cancel{x + 1}',
  '\\bcancel{y}',
  '\\xcancel{z}',
  '\\xleftarrow[a]{b}',
  '\\xrightarrow{f}',
  '\\sqrt{\\frac{a^2 + b^2}{c}}',
  '\\begin{pmatrix} 1 & 2 \\\\ 3 & 4 \\end{pmatrix}',
  '\\LaTeX',
];
for (const expr of formulas) {
  const html = renderMarkdownHtml(`$$${expr}$$`, false);
  assert.ok(html.includes('<math'), `Missing <math> for ${expr}`);
  assert.ok(!html.includes('katex-error'), `KaTeX error for ${expr}: ${html}`);
  const ref = katexReal.renderToString(expr, { output: 'mathml', displayMode: true, throwOnError: true });
  assert.ok(html.includes(ref), `MathML mismatch for ${expr}`);
}
console.log('KATEX_PARITY_OK:' + formulas.length);
"""
    proc = subprocess.run(
        [NODE_BIN, "--input-type=module", "-e", script],
        cwd=str(REPO_ROOT / "ui"),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"KaTeX parity check failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "KATEX_PARITY_OK:14" in proc.stdout


def test_browser_end_to_end_ui_ux_flows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Layer 3 (Real Headless Chromium E2E): Drives real UI flows against isolated live ConcileServer."""
    pw_path = _find_playwright_module_path()
    if not pw_path or not NODE_BIN:
        pytest.skip("Playwright/Node not installed in this environment")

    srv, orch, log, httpd, thread, base = _start_isolated_http_server(tmp_path, monkeypatch)
    ws_dir = tmp_path / "workspace"
    try:
        # Gate used to hold seat 1 mid-turn during the serial queued-note E2E scenario.
        serial_gate = threading.Event()
        serial_gate.set()
        serial_entered = threading.Event()
        autopilot_phase = {"mode": "idle"}
        observed_prompts: Dict[str, List[str]] = {"agy": [], "codex": []}

        def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
            observed_prompts["agy"].append(prompt)
            if "HOLD_SERIAL_TURN" in prompt:
                serial_entered.set()
                serial_gate.wait(timeout=10.0)
                return {
                    "response": "Serial seat 1 finished cleanly.",
                    "thread_id": "agy-ui-1",
                    "transport": "agy_mock",
                    "model": "gemini-4-neon",
                }
            if "MATH_TEST" in prompt:
                return {
                    "response": r"Formula check: $\overrightarrow{AB} + \underbrace{a+b}_{n} + \widehat{xyz} + \cancel{x}$",
                    "thread_id": "agy-ui-1",
                    "transport": "agy_mock",
                    "model": "gemini-4-neon",
                }
            return {
                "response": 'Neon done.\n[CONCILE_STATUS status=done reason="ready"]',
                "thread_id": "agy-ui-1",
                "transport": "agy_mock",
                "model": "gemini-4-neon",
            }

        def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
            observed_prompts["codex"].append(prompt)
            if "/btw" in prompt or "SIDE QUESTION" in prompt:
                return {
                    "response": "Quick `/btw` reply about @neon.",
                    "thread_id": "codex-ui-1",
                    "transport": "codex_mock",
                    "model": "gpt-6.2-astra",
                }
            if "HOLD_SERIAL_TURN" in prompt:
                return {
                    "response": "Serial seat 2 completed with pre-turn guidance.",
                    "thread_id": "codex-ui-1",
                    "transport": "codex_mock",
                    "model": "gpt-6.2-astra",
                }
            if autopilot_phase["mode"] == "stagnate":
                return {
                    "response": 'Still thinking.\n[CONCILE_STATUS status=continue reason="thinking"]',
                    "thread_id": "codex-ui-1",
                    "transport": "codex_mock",
                    "model": "gpt-6.2-astra",
                }
            (ws_dir / "browser_e2e_out.txt").write_text(f"done-{len(observed_prompts['codex'])}\n", encoding="utf-8")
            return {
                "response": 'All steps verified.\n[CONCILE_STATUS status=done reason="verified"]',
                "thread_id": "codex-ui-1",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
            }

        monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy)
        monkeypatch.setattr(orch.agy, "run_turn", fake_agy)
        monkeypatch.setattr(orch.codex, "run_turn", fake_codex)

        # Create initial room in isolated DB
        room = log.create_room(
            title="Browser E2E Room",
            workspace_path=str(ws_dir),
            seat_configs=[
                {"handle": "neon", "label": "Gemini 4 Neon", "provider": "antigravity", "model": "gemini-4-neon", "effort": "medium", "access_mode": "turbo", "enabled": True},
                {"handle": "astra", "label": "GPT-6.2-Astra", "provider": "codex", "model": "gpt-6.2-astra", "effort": "medium", "access_mode": "full-access", "enabled": True},
            ],
            default_access_mode="full-access",
            auto_mode="off",
            auto_max_rounds=5,
        )
        rid = room["room_id"]

        # Add a tiny local control helper endpoint only for this test via monkeypatching HTTP isn't needed;
        # we coordinate serial gate and event injection via tiny flag files in `tmp_path` polled by a background thread!
        ctrl_dir = tmp_path / "e2e_ctrl"
        ctrl_dir.mkdir()
        stop_ctrl = threading.Event()

        def _ctrl_loop() -> None:
            while not stop_ctrl.is_set():
                if (ctrl_dir / "arm_serial").exists():
                    (ctrl_dir / "arm_serial").unlink()
                    serial_entered.clear()
                    serial_gate.clear()
                    (ctrl_dir / "serial_armed").write_text("1")
                if (ctrl_dir / "release_serial").exists():
                    (ctrl_dir / "release_serial").unlink()
                    serial_gate.set()
                    (ctrl_dir / "serial_released").write_text("1")
                if (ctrl_dir / "set_stagnate").exists():
                    (ctrl_dir / "set_stagnate").unlink()
                    autopilot_phase["mode"] = "stagnate"
                    (ctrl_dir / "stagnate_set").write_text("1")
                if (ctrl_dir / "set_finish").exists():
                    (ctrl_dir / "set_finish").unlink()
                    autopilot_phase["mode"] = "finish"
                    (ctrl_dir / "finish_set").write_text("1")
                if (ctrl_dir / "inject_late_btw_reply").exists():
                    (ctrl_dir / "inject_late_btw_reply").unlink()
                    # Counterfactual #1 (room_92c3a1a8 seq=280 + seq=281): a historical `/btw` reply arriving
                    # AFTER `stop_andon` (without `metadata.slash` on the reply, matched via earlier `/btw` round_id)
                    evs_all = log.list_events(rid, limit=200)
                    earlier_btw_q = next(
                        (e for e in evs_all if e["kind"] == "question" and isinstance(e["metadata"].get("slash"), dict) and e["metadata"]["slash"].get("name") == "btw"),
                        None,
                    )
                    log.append_event(
                        rid,
                        author_seat="astra",
                        kind="proposal",
                        round_id=(earlier_btw_q["round_id"] if earlier_btw_q else "rnd_pre_pause_btw"),
                        content="Late arriving pre-pause `/btw` side reply.",
                        metadata={"provider": "codex", "model": "gpt-6.2-astra"},
                    )
                    (ctrl_dir / "late_btw_reply_injected").write_text("1")
                if (ctrl_dir / "inject_need_human").exists():
                    (ctrl_dir / "inject_need_human").unlink()
                    # A legacy pause note lost the question. Its redacted source is still available.
                    prefix = "Rendering complete. " * 12
                    assert len(prefix) == 240
                    log.append_event(
                        rid, author_seat="astra", kind="proposal",
                        content=f'Finished.\n[CONCILE_STATUS status=need_human reason="{prefix}choose option A or B"]',
                        metadata={"autopilot": {"status": "need_human", "round": 1,
                                                "explicit": True, "reason": prefix}},
                    )
                    log.append_event(
                        rid,
                        author_seat="user",
                        kind="system_note",
                        content=f"[Autopilot] Paused — input needed (@astra: {prefix}).",
                        metadata={
                            "autopilot": True,
                            "autopilot_event": "stop_andon",
                            "reason_code": "need_human",
                            "auto_mode": "complete",
                            "round": 1,
                            "resumable": False,
                        },
                    )
                    (ctrl_dir / "need_human_injected").write_text("1")
                if (ctrl_dir / "inject_usage_limit").exists():
                    (ctrl_dir / "inject_usage_limit").unlink()
                    log.append_event(
                        rid,
                        author_seat="user",
                        kind="system_note",
                        content="[Autopilot] Paused — provider usage limit reached on @astra.",
                        metadata={
                            "autopilot": True,
                            "autopilot_event": "stop_andon",
                            "reason_code": "usage_limit",
                            "auto_mode": "complete",
                            "round": 2,
                            "resumable": True,
                        },
                    )
                    (ctrl_dir / "usage_limit_injected").write_text("1")
                time.sleep(0.03)

        ctrl_thread = threading.Thread(target=_ctrl_loop, daemon=True)
        ctrl_thread.start()

        cap = srv.session_manager.mint_capability()["capability"]
        start_url = f"{base}/#cap={cap}"

        driver_path = tmp_path / "e2e_driver.cjs"
        driver_path.write_text(
            r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require(process.argv[2]);

const startUrl = process.argv[3];
const ctrlDir = process.argv[4];

function signalAndWait(triggerName, ackName, timeoutMs = 8000) {
  fs.writeFileSync(path.join(ctrlDir, triggerName), '1');
  const start = Date.now();
  while (Date.now() - start < timeoutMs) {
    if (fs.existsSync(path.join(ctrlDir, ackName))) {
      fs.unlinkSync(path.join(ctrlDir, ackName));
      return;
    }
    Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 20);
  }
  throw new Error(`Timed out waiting for ctrl ack ${ackName}`);
}

(async () => {
  const browser = await chromium.launch({ headless: true });
  const context = await browser.newContext({ viewport: { width: 1280, height: 820 } });
  const page = await context.newPage();

  const pageErrors = [];
  const consoleErrors = [];
  page.on('pageerror', (e) => pageErrors.push(String(e)));
  page.on('console', (msg) => {
    if (msg.type() === 'error') consoleErrors.push(msg.text());
  });

  await page.goto(startUrl, { waitUntil: 'domcontentloaded' });
  await page.waitForSelector('#concile-composer', { timeout: 10000 });
  await page.locator('#concile-providers').click();
  await page.waitForSelector('.seat-cfg-card', { timeout: 10000 });

  // 1. Capability token MUST be stripped from URL hash after exchange
  await page.waitForFunction(() => !window.location.hash.includes('cap='), { timeout: 5000 });
  assert.equal(pageErrors.length, 0, `Page errors on boot: ${pageErrors.join('; ')}`);

  // 2. Provider/Model auto-sync & inline @handle rename + clear-to-auto-follow
  // Hold the custom rename while the user clears it and switches models. Each save
  // replaces the complete seat list, so a later edit must never overtake it.
  let holdRename;
  const renameGate = new Promise(resolve => { holdRename = resolve; });
  const renamePending = page.waitForRequest(r => r.url().includes('/api/tool') &&
    r.postDataJSON()?.arguments?.seat_configs?.[0]?.handle === 'planner', { timeout: 8000 });
  const saved = [];
  const saveSeats = async route => {
    const args = route.request().postDataJSON()?.arguments;
    if (args?.action !== 'update_seats') return route.continue();
    if (args.seat_configs[0].handle === 'planner') {
      await renameGate;
    }
    const response = await route.fetch();
    const reply = (await response.json()).structuredContent;
    saved.push(reply?.room?.seat_configs?.[0]?.handle || reply?.error || 'missing seat');
    await route.fulfill({ response });
  };
  await page.route('**/api/tool', saveSeats);
  const firstModelSel = page.locator('.seat-cfg-card').nth(0).locator('.seat-cfg-field').nth(1).locator('select');
  await firstModelSel.selectOption('gemini-4-carbon');
  await page.waitForFunction(
    () => document.querySelectorAll('.seat-handle-btn')[0]?.textContent?.trim() === '@carbon',
    { timeout: 5000 },
  );
  await page.locator('.seat-handle-btn').nth(0).click();
  const handleInp = page.locator('.seat-handle-input');
  await handleInp.fill('planner');
  await handleInp.press('Enter');
  await page.waitForFunction(
    () => document.querySelectorAll('.seat-handle-btn')[0]?.textContent?.trim() === '@planner',
    { timeout: 5000 },
  );
  await renamePending;
  // Restore auto-derived handle by clearing & switching back to gemini-4-neon -> @neon
  await page.locator('.seat-handle-btn').nth(0).click();
  await page.locator('.seat-handle-input').fill('');
  await page.locator('.seat-handle-input').press('Enter');
  await page.waitForFunction(
    () => document.querySelectorAll('.seat-handle-btn')[0]?.textContent?.trim() === '@carbon',
    { timeout: 5000 },
  );
  await firstModelSel.selectOption('gemini-4-neon');
  await page.waitForFunction(
    () => document.querySelectorAll('.seat-handle-btn')[0]?.textContent?.trim() === '@neon',
    { timeout: 5000 },
  );

  const neonSaved = page.waitForResponse(r => r.url().includes('/api/tool') &&
    r.request().postDataJSON()?.arguments?.seat_configs?.[0]?.handle === 'neon', { timeout: 8000 });
  holdRename();
  await neonSaved;
  assert.deepEqual(saved, ['carbon', 'planner', 'carbon', 'neon']);
  await page.unroute('**/api/tool', saveSeats);
  await page.locator('#concile-providers').click();
  // 3. Composer route previews: /goal serial warning + /btw leading-mention scoping & auto_mode context
  const composer = page.locator('#concile-composer');
  const routePreview = page.locator('.route-preview');

  await composer.fill('/goal build module');
  await page.waitForFunction(
    () => (document.querySelector('.route-preview')?.textContent || '').includes('serial in shared folder'),
    { timeout: 3000 },
  );

  await composer.fill('@astra /btw What did @neon change?');
  await page.waitForFunction(() => {
    const txt = document.querySelector('.route-preview')?.textContent || '';
    return txt.includes('@astra') && !txt.includes('@neon') && txt.includes('(side question)') && !txt.includes('keeps Autopilot running');
  }, { timeout: 3000 });

  // Turn Autopilot ON -> `/btw` preview updates to mention Autopilot!
  await page.locator('.auto-quick-sel').selectOption('complete');
  await page.waitForFunction(() => {
    const txt = document.querySelector('.route-preview')?.textContent || '';
    return txt.includes('keeps Autopilot running') && txt.includes('@astra') && !txt.includes('@neon');
  }, { timeout: 3000 });

  // 4. Send `/btw` side question -> verify user `/btw` pill AND reply card `.btw-reply` + `/btw` pill
  await page.locator('.composer-actions .btn-primary').click();
  await page.waitForSelector('.history-zone .msg-card.btw-reply .pill.slash-pill', { timeout: 8000 });
  const btwReplyPill = await page.locator('.history-zone .msg-card.btw-reply .pill.slash-pill').first().textContent();
  assert.equal(btwReplyPill.trim(), '/btw');

  // 5. Serial queued seat inline note flow (hold seat 1 so seat 2 stays visibly `queued`)
  const offUpd1 = page.waitForResponse(
    (r) => r.url().includes('/api/tool') && (r.request().postData() || '').includes('"auto_mode":"off"'),
    { timeout: 5000 },
  );
  await page.locator('.auto-quick-sel').selectOption('off');
  await offUpd1;
  // Toggle Serial room mode in provider panel
  await page.locator('#concile-providers').click();
  await page.waitForSelector('.room-runtime-bar', { timeout: 3000 });
  const serialUpd = page.waitForResponse(
    (r) => r.url().includes('/api/tool') && (r.request().postData() || '').includes('"serial_writers":true'),
    { timeout: 5000 },
  );
  await page.locator('.room-runtime-bar .seg').nth(0).locator('button').nth(1).click();
  await serialUpd;
  await page.locator('#concile-providers').click();
  signalAndWait('arm_serial', 'serial_armed');

  await composer.fill('HOLD_SERIAL_TURN verify queued note');
  await page.locator('.composer-actions .btn-primary').click();

  // Wait for queued card's inline Queue note input & submit a queued note!
  await page.waitForSelector('.live-zone .msg-card.queued .steer-row input', { timeout: 8000 });
  // Check composer preview when targeting the queued seat directly
  await composer.fill('@astra check edge case');
  await page.waitForFunction(
    () => (document.querySelector('.route-preview')?.textContent || '').includes('pre-turn note'),
    { timeout: 3000 },
  );
  await composer.fill('');

  const qInput = page.locator('.live-zone .msg-card.queued .steer-row input');
  await qInput.fill('Focus on lock safety');
  await page.locator('.live-zone .msg-card.queued .steer-row .btn').click();
  await page.waitForSelector('.history-zone .user-msg.queued-note', { timeout: 6000 });
  const qNoteBody = await page.locator('.history-zone .user-msg.queued-note .queued-note-body').last().textContent();
  assert.ok(qNoteBody.includes('Focus on lock safety'), `Unexpected queued note body: ${qNoteBody}`);

  // Release serial gate and wait for both seats to finish cleanly
  signalAndWait('release_serial', 'serial_released');
  await page.waitForFunction(() => document.querySelectorAll('.live-zone .msg-card').length === 0, { timeout: 10000 });

  // 6. Autopilot pause card lifecycle: stagnation -> focused reply -> superseded after completion
  const autoUpdPromise = page.waitForResponse(
    (r) => r.url().includes('/api/tool') && (r.request().postData() || '').includes('"auto_mode":"complete"'),
    { timeout: 5000 },
  );
  await page.locator('.auto-quick-sel').selectOption('complete');
  await autoUpdPromise;
  signalAndWait('set_stagnate', 'stagnate_set');
  await composer.fill('@astra STAGNATE_NOW');
  await page.locator('.composer-actions .btn-primary').click();

  const pauseSel = '.history-zone .sys-note.autopilot-paused[data-pause-reason="stagnation"]';
  await page.waitForSelector(pauseSel, { timeout: 10000 });
  const contBtn = page.locator(`${pauseSel} .autopilot-pause-btn`);
  assert.equal(await contBtn.isVisible(), true);
  assert.ok((await contBtn.getAttribute('class')).includes('btn-primary'));

  // Counterfactual #1a: Late pre-pause `/btw` reply (like room_92c3a1a8 seq=280 + seq=281) MUST NOT supersede pause card!
  signalAndWait('inject_late_btw_reply', 'late_btw_reply_injected');
  await page.waitForFunction(
    () => (document.querySelector('.history-zone')?.textContent || '').includes('Late arriving pre-pause'),
    { timeout: 6000 },
  );
  assert.equal(await contBtn.isVisible(), true, 'Late /btw reply must NOT hide Continue button');
  assert.equal(await page.locator(pauseSel).evaluate((el) => el.classList.contains('superseded')), false);

  // Counterfactual #1b: Fresh post-pause `/btw` side question MUST ALSO keep ▶ Continue visible & active!
  await composer.fill('@astra /btw Quick check while paused');
  await page.locator('.composer-actions .btn-primary').click();
  await page.waitForFunction(
    // The reply can arrive one snapshot before the run settles and releases Continue.
    (selector) => document.querySelectorAll('.history-zone .msg-card.btw-reply').length >= 2
      && Boolean(document.querySelector(selector + ' .autopilot-pause-btn:enabled')),
    pauseSel, { timeout: 8000 },
  );
  assert.equal(await contBtn.isVisible(), true, 'Post-pause /btw must NOT hide Continue button');
  assert.equal(await contBtn.isDisabled(), false, 'Post-pause /btw must keep Continue enabled');

  // A pause cannot silently broadcast a new task or discard a draft.
  signalAndWait('set_finish', 'finish_set');
  const sends = [];
  page.on('request', req => {
    if (req.url().endsWith('/api/tool') && req.postDataJSON()?.arguments?.action === 'send')
      sends.push(req.postDataJSON().arguments.prompt);
  });
  await composer.fill('@astra Verify only the missing step');
  await contBtn.click();
  assert.equal(await page.evaluate(() => document.activeElement.id), 'concile-composer');
  assert.equal(await composer.inputValue(), '@astra Verify only the missing step');
  assert.deepEqual(sends, []);
  await page.locator('.composer-actions .btn-primary').click();
  // Wait for Autopilot completion and verify older stagnation pause card became superseded (button hidden!)
  await page.waitForFunction(() => {
    const pause = document.querySelector('.history-zone .sys-note.autopilot-paused[data-pause-reason="stagnation"]');
    const btn = pause?.querySelector('.autopilot-pause-btn');
    return Boolean(pause?.classList.contains('superseded') && btn && getComputedStyle(btn).display === 'none');
  }, { timeout: 10000 });

  // The outgoing question alone retires the card. Wait until the terminal note
  // is visible before injecting the next pause so no late reply can supersede it.
  await page.locator('.history-zone .sys-note').filter({hasText:'[Autopilot] Completed'}).waitFor();

  assert.deepEqual(sends, ['@astra Verify only the missing step']);
  // 7. `need_human` pause -> renders `✎ Reply` focusing composer WITHOUT auto-sending
  signalAndWait('inject_need_human', 'need_human_injected');
  const nhSel = '.history-zone .sys-note.autopilot-paused[data-pause-reason="need_human"]';
  await page.waitForSelector(`${nhSel} .autopilot-pause-btn[data-pause-action="reply"]`, { timeout: 8000 });
  // Offscreen history items use content-visibility: auto. Inspect the actual rendered text.
  await page.locator(nhSel).scrollIntoViewIfNeeded();
  await page.waitForFunction((selector) => Boolean(document.querySelector(selector + ' > span')?.innerText),
    nhSel, { timeout: 8000 });
  assert.match(await page.locator(nhSel + ' > span').innerText(), /choose option A or B/);
  const eventsBeforeReplyClick = await page.locator('.history-zone > *').count();
  await page.locator(`${nhSel} .autopilot-pause-btn[data-pause-action="reply"]`).click();
  const focusedId = await page.evaluate(() => document.activeElement?.id || '');
  assert.equal(focusedId, 'concile-composer', 'need_human Reply button must focus composer textarea');
  assert.equal(await page.locator('.history-zone > *').count(), eventsBeforeReplyClick, 'need_human Reply must not auto-send');

  // 8. `usage_limit` pause -> secondary `.btn` (NOT `.btn-primary`) & supersedes `need_human` card
  signalAndWait('inject_usage_limit', 'usage_limit_injected');
  const ulSel = '.history-zone .sys-note.autopilot-paused[data-pause-reason="usage_limit"]';
  await page.waitForSelector(`${ulSel} .autopilot-pause-btn`, { timeout: 8000 });
  const ulCls = await page.locator(`${ulSel} .autopilot-pause-btn`).getAttribute('class');
  assert.ok(!ulCls.includes('btn-primary'), `usage_limit CTA should be secondary button, got: ${ulCls}`);
  await page.waitForFunction(() => {
    const nhBtn = document.querySelector('.history-zone .sys-note.autopilot-paused[data-pause-reason="need_human"] .autopilot-pause-btn');
    return Boolean(nhBtn && getComputedStyle(nhBtn).display === 'none');
  }, { timeout: 5000 });

  // 9. KaTeX stretchy MathML live render (zero `.katex-error`, real non-zero `<math>` box)
  const offUpd2 = page.waitForResponse(
    (r) => r.url().includes('/api/tool') && (r.request().postData() || '').includes('"auto_mode":"off"'),
    { timeout: 5000 },
  );
  await page.locator('.auto-quick-sel').selectOption('off');
  await offUpd2;
  await composer.fill('@neon MATH_TEST');
  await page.locator('.composer-actions .btn-primary').click();
  await page.waitForSelector('.history-zone .msg-card math', { timeout: 8000 });
  const mathStats = await page.evaluate(() => {
    const maths = Array.from(document.querySelectorAll('.history-zone .msg-card math'));
    const errs = document.querySelectorAll('.katex-error').length;
    const rect = maths[maths.length - 1]?.getBoundingClientRect();
    return { count: maths.length, errs, w: rect?.width || 0, h: rect?.height || 0 };
  });
  assert.ok(mathStats.count >= 1, 'Expected at least 1 rendered <math> element');
  assert.equal(mathStats.errs, 0, 'Expected zero .katex-error elements');
  assert.ok(mathStats.w > 10 && mathStats.h > 8, `Degenerate <math> box: ${JSON.stringify(mathStats)}`);

  // 10. Multilingual switching (DE -> zh-TW -> EN) with zero raw keys
  const langSel = page.locator('.lang-select');
  await langSel.selectOption('de');
  await page.waitForFunction(
    () => (document.querySelector('.composer-actions .btn-primary')?.textContent || '').trim() === 'Senden',
    { timeout: 5000 },
  );
  await langSel.selectOption('zh-TW');
  await page.waitForFunction(
    () => (document.querySelector('.composer-actions .btn-primary')?.textContent || '').trim() === '傳送',
    { timeout: 5000 },
  );
  await langSel.selectOption('en');
  await page.waitForFunction(
    () => (document.querySelector('.composer-actions .btn-primary')?.textContent || '').trim() === 'Send',
    { timeout: 5000 },
  );

  // 11. Narrow viewport (460px) responsive check: zero horizontal page overflow
  await page.setViewportSize({ width: 460, height: 800 });
  await page.waitForTimeout(150);
  const overflow = await page.evaluate(() => ({
    scrollW: document.documentElement.scrollWidth,
    innerW: window.innerWidth,
  }));
  assert.ok(overflow.scrollW <= overflow.innerW + 2, `Horizontal overflow at 460px: ${JSON.stringify(overflow)}`);

  assert.equal(pageErrors.length, 0, `Unhandled page errors: ${pageErrors.join('; ')}`);
  assert.equal(consoleErrors.length, 0, `Console errors: ${consoleErrors.join('; ')}`);

  await browser.close();
  console.log('BROWSER_UI_E2E_OK');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
""",
            encoding="utf-8",
        )

        proc = subprocess.run(
            [NODE_BIN, str(driver_path), pw_path, start_url, str(ctrl_dir)],
            capture_output=True,
            text=True,
            timeout=90,
        )
        stop_ctrl.set()
        ctrl_thread.join(timeout=2)
        if proc.returncode != 0 and ("Executable doesn't exist" in proc.stderr or "Cannot find module" in proc.stderr):
            pytest.skip(f"Chromium binary unavailable in this environment: {proc.stderr[:200]}")
        assert proc.returncode == 0, f"Browser UI/UX E2E failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        assert "BROWSER_UI_E2E_OK" in proc.stdout
    finally:
        serial_gate.set()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
        orch.close()
        log.close()


def test_browser_provider_switch_and_route_parity(tmp_path, monkeypatch):
    """Compare the shipped preview with the turn planner, and a real provider change with SQLite."""
    from concile.slash_commands import parse_slash_command
    from concile.turns.plan import SendCommand, route_send

    pw = _find_playwright_module_path()
    if not pw or not NODE_BIN:
        pytest.skip("Playwright/Node not installed in this environment")
    srv, orch, log, httpd, thread, base = _start_isolated_http_server(tmp_path, monkeypatch)
    try:
        catalog = orch.get_catalog()
        catalog["providers"]["codex"]["accessModes"] = orch.catalog._localized_access_modes("codex", "en")
        room = log.create_room(
            title="Routing", auto_mode="off", workspace_path=str(tmp_path / "workspace"), default_access_mode="read-only",
            seat_configs=[{"handle": "alpha", "provider": "claude", "model": "claude-opus-4-6"},
                          {"handle": "beta", "provider": "antigravity", "model": "gemini-4-neon"}])
        seats = room["seat_configs"]
        prompts = ["@alpha /discuss Audit", "/discuss @alpha Audit", "@alpha Audit", "@alpha /btw ask @beta",
                   "/goal ask @alpha", "@beta /goal ask @alpha", "@agy Audit", "/discuss @unknown"]
        cap = srv.session_manager.mint_capability()["capability"]
        script = r"""
const { chromium } = require(process.argv[1]);
const { url, prompts } = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
(async () => {
  const browser = await chromium.launch({headless:true});
  try {
    const page = await browser.newPage({viewport:{width:1360,height:900}});
    page.setDefaultTimeout(7000);
    await page.goto(url);
    await page.waitForFunction(() => document.querySelector('.title-input')?.value === 'Routing');
    const previews = [];
    for (const msg of prompts) {
      await page.fill('#concile-composer', msg);
      previews.push(await page.locator('.route-preview').textContent());
    }
    await page.locator('#concile-providers').click();
    const field = page.locator('.seat-cfg-card.prov-claude .seat-cfg-field').first().locator('select');
    const reply = page.waitForResponse(r => r.url().endsWith('/api/tool') &&
        JSON.parse(r.request().postData() || '{}').arguments?.action === 'update_seats');
    await field.selectOption('codex');
    await (await reply).finished();
    const card = page.locator('.seat-cfg-card.prov-codex');
    await card.locator('.seat-policy-warn').waitFor();
    console.log(JSON.stringify(previews));
  } finally { await browser.close(); }
})().catch(e => { console.error(e.message); process.exitCode = 1; });
"""
        run = subprocess.run([NODE_BIN, "-e", script, pw], capture_output=True, text=True, timeout=35,
                             input=json.dumps({"url": base + "/#cap=" + cap, "prompts": prompts}))
        if run.returncode and "Executable doesn't exist" in run.stderr:
            pytest.skip("Chromium not installed")
        if run.returncode:
            pytest.fail(run.stderr.replace(cap, "[redacted]")[:600])
        actual = log.get_room(room["room_id"])["seat_configs"][0]
        assert (actual["provider"], actual["access_mode"]) == ("codex", "read-only")
        previews = json.loads(run.stdout)
        assert len(previews) == len(prompts)
        for msg, preview in zip(prompts, previews):
            route = route_send(SendCommand(msg), parse_slash_command(msg), seats)
            assert [s["handle"] for s in seats if "@" + s["handle"] in preview] == [
                s["handle"] for s in route.targets], (msg, preview)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
        orch.close()
        log.close()


def test_browser_context_review_and_waiting_peer(tmp_path, monkeypatch):
    """Use keyboard confirmation, switch rooms, and verify the gap reservation survived."""
    pw = _find_playwright_module_path()
    if not pw or not NODE_BIN:
        pytest.skip("Playwright/Node not installed in this environment")
    srv, orch, log, httpd, thread, base = _start_isolated_http_server(tmp_path, monkeypatch)
    try:
        seats = [{"handle": "alpha", "provider": "codex", "model": "gpt-6.2-astra"},
                 {"handle": "beta", "provider": "antigravity", "model": "gemini-4-neon"}]

        def room(title):
            return log.create_room(title=title, workspace_path=str(tmp_path / "workspace"),
                                   auto_mode="complete", seat_configs=seats)["room_id"]

        other = room("Waiting")
        run = log.create_run(room_id=other, round_id="one", mode="chat", prompt_preview="ask", seat_configs=seats)
        log.coalescer.update_seat(run["run_id"], "beta", {
            "status": "streaming", "activity": "Tool",
            "partial_text": '[CONCILE_STATUS status=continue to=@alpha]\n' * 42})
        log.append_event(other, author_seat="user", kind="system_note", content="Peer deferred", metadata={
            "autopilot_event": "peer_request", "source_seat": "alpha", "target_seat": "beta",
            "target_run_id": run["run_id"], "check_at": time.time() + 300, "signal": "discuss"})
        rid = room("Evidence")
        log.upsert_seat_session(rid, "alpha", external_thread_id="warm")
        ev = log.append_event(rid, author_seat="beta", kind="proposal", content="abcdefghij")
        ranges = [{"seq": ev["seq"], "chars": 10, "ranges": [[0, 2], [8, 10]]}]
        log.acknowledge_delivered_events(rid, "alpha", [], projected_ranges=ranges)
        answer = log.append_event(rid, author_seat="alpha", kind="proposal", content="Review output",
                                  metadata={"delivered_ranges": ranges})
        goal = orch.ledger.create_goal(room_id=rid, seat_handle="alpha", provider="codex", objective="Check task")
        orch.ledger.transition_goal(goal["goal_id"], status="blocked", checkpoint={"review_event_id": answer["event_id"]})
        cap = srv.session_manager.mint_capability()["capability"]
        script = r"""
const { chromium } = require(process.argv[1]);
const url = require("node:fs").readFileSync(0, "utf8");
(async () => {
  const browser = await chromium.launch({headless:true});
  try {
    const page = await browser.newPage({viewport:{width:1440,height:900}});
    page.setDefaultTimeout(6000);
    await page.goto(url);
    const select = title => page.locator('.room-item-title').filter({hasText:title}).first().click();
    await select('Evidence');
    await page.locator('.telemetry-pill').filter({hasText:'[0,2)'}).first().waitFor();
    async function confirm(text, body) {
      const btn = page.locator('.ctx-chip').filter({hasText:text});
      await btn.press('Enter');
      await page.locator('.confirm-body').filter({hasText:body}).waitFor();
      await page.locator('.confirm-actions .btn-primary').press('Enter');
    }
    await confirm('Load gap', '[2,8)');
    const queued = page.locator('.ctx-chip:disabled').filter({hasText:'queued'});
    await queued.waitFor();
    await confirm('Confirm goal', 'Review output');
    await page.locator('.ctx-chip').filter({hasText:'Confirm goal'}).waitFor({state:'detached'});
    await select('Waiting');
    const info = page.locator('.peer-progress').filter({hasText:'Repeated status'});
    await info.waitFor();
    if ((await info.count()) !== 1 || !(await info.innerText()).includes('Check in')) throw Error('peer evidence');
    await select('Evidence');
    await queued.waitFor();
  } finally { await browser.close(); }
})().catch(e => { console.error(e.message); process.exitCode = 1; });
"""
        proc = subprocess.run([NODE_BIN, "-e", script, pw], capture_output=True, text=True, timeout=40,
                              input=base + "/#cap=" + cap)
        if proc.returncode and "Executable doesn't exist" in proc.stderr:
            pytest.skip("Chromium not installed")
        if proc.returncode:
            pytest.fail(proc.stderr.replace(cap, "[redacted]")[:700])
        assert log.get_seat_session(rid, "alpha")["context_gaps"][0]["requested"]
        assert orch.ledger.get_goal(goal["goal_id"])["status"] == "completed"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
        orch.close()
        log.close()
