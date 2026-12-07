"""Comprehensive i18n tests covering Python backend, SQLite persistence, Hermes plugin, and TypeScript UI."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

from concile.dispatch_models import SendRequest
from concile.event_log import EventLog
from concile.i18n import _MESSAGES, SUPPORTED_LOCALES, normalize_locale, resolve_locale, t, use_locale
from concile.orchestrator import ConcileOrchestrator, detect_dissent, parse_mentions
from concile.slash_commands import get_slash_commands
from concile_server import ConcileServer

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_locale_normalization_and_env_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    assert normalize_locale("en") == "en"
    assert normalize_locale("en-US") == "en"
    assert normalize_locale("en_GB.UTF-8") == "en"
    assert normalize_locale("tw") == "zh-TW"
    assert normalize_locale("zh-TW") == "zh-TW"
    assert normalize_locale("zh_Hant_TW") == "zh-TW"
    assert normalize_locale("zh-HK") == "zh-TW"
    assert normalize_locale("zh") == "zh-TW"
    assert normalize_locale("de") == "de"
    assert normalize_locale("de_DE.UTF-8") == "de"
    assert normalize_locale("fr-FR") is None
    assert normalize_locale("") is None

    monkeypatch.setenv("CONCILE_LANG", "zh-TW")
    assert resolve_locale() == "zh-TW"
    assert resolve_locale(explicit="en") == "en"
    assert resolve_locale(stored="de") == "de"

    monkeypatch.delenv("CONCILE_LANG", raising=False)
    monkeypatch.setenv("LC_ALL", "C")
    monkeypatch.setenv("LANG", "C")
    assert resolve_locale() == "en"


def test_backend_message_key_parity_and_contextvar() -> None:
    en_keys = set(_MESSAGES["en"].keys())
    for loc in SUPPORTED_LOCALES:
        assert set(_MESSAGES[loc].keys()) == en_keys, f"Key mismatch in locale {loc}"
        for k, v in _MESSAGES[loc].items():
            assert isinstance(v, str) and v.strip(), f"Empty message {loc}:{k}"

    with use_locale("zh-TW"):
        assert "已保留現有工作階段" in t("agy.cancelled")
        assert "部分失敗" in t("dissent.partial_failure", handles="@codex")
    with use_locale("en"):
        assert "existing session preserved" in t("agy.cancelled")


def test_slash_commands_localized_parity() -> None:
    en_cmds = get_slash_commands("en")
    tw_cmds = get_slash_commands("zh-TW")
    de_cmds = get_slash_commands("de")
    names = [c["name"] for c in en_cmds]
    assert [c["name"] for c in tw_cmds] == names
    assert [c["name"] for c in de_cmds] == names
    assert any("原生" in b for b in tw_cmds[0]["badges"])
    assert any("native" in b for b in en_cmds[0]["badges"])
    assert any("nativ" in b for b in de_cmds[0]["badges"])


def test_locale_persisted_in_db_and_server_dispatch(tmp_path: Path, monkeypatch) -> None:
    log = EventLog(db_path=tmp_path / "concile.db")
    try:
        assert log.get_locale() == ""
        orch = ConcileOrchestrator(event_log=log)
        monkeypatch.setattr(orch.catalog, "_get_providers", lambda force_refresh: {"codex": {}})
        monkeypatch.setattr(orch.codex, "list_skills", lambda *args: [])
        monkeypatch.setattr(orch.codex, "supports_structured_interview", lambda: False)
        monkeypatch.setattr(orch.agy, "list_agents", lambda: [])
        srv = ConcileServer(orch)

        # Switch to Traditional Chinese (Taiwan) via `tw` alias
        res = srv.handle_rpc(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "concile_app_dispatch", "arguments": {"action": "set_locale", "locale": "tw"}},
            }
        )
        assert res is not None
        assert res["result"]["isError"] is False
        assert res["result"]["structuredContent"]["locale"] == "zh-TW"
        assert log.get_locale() == "zh-TW"

        # State snapshot includes persisted locale
        state = srv.handle_rpc(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "concile_app_state", "arguments": {}},
            }
        )
        assert state["result"]["structuredContent"]["locale"] == "zh-TW"

        # Default room title uses persisted locale when omitted
        created = srv.handle_rpc(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "concile_app_dispatch", "arguments": {"action": "create_room"}},
            }
        )
        assert created["result"]["structuredContent"]["room"]["title"] == "新多模型對話"

        # Catalog respects explicit locale override & persisted locale
        cat_tw = orch.get_catalog(locale="zh-TW")
        assert cat_tw["locale"] == "zh-TW"
        assert cat_tw["providers"]["codex"]["accessModes"][0]["label"] == "唯讀"
        assert cat_tw["slashCommands"][0]["usage"] == "/goal <目標>"

        cat_en = orch.get_catalog(locale="en")
        assert cat_en["locale"] == "en"
        assert cat_en["providers"]["codex"]["accessModes"][0]["label"] == "Read-Only"
        assert cat_en["slashCommands"][0]["usage"] == "/goal <objective>"

        # Invalid locale raises clean error
        bad = srv.handle_rpc(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "concile_app_dispatch", "arguments": {"action": "set_locale", "locale": "klingon"}},
            }
        )
        assert bad["result"]["isError"] is True
    finally:
        log.close()


def test_dissent_and_tw_mentions() -> None:
    seats = [
        {"handle": "antigravity", "provider": "antigravity", "model": "gemini-4-neon", "label": "AGY", "profile": "", "enabled": True},
        {"handle": "codex", "provider": "codex", "model": "gpt-6", "label": "Codex", "profile": "", "enabled": True},
    ]
    assert len(parse_mentions("@全部 請審查這段程式碼", seats)) == 2
    assert len(parse_mentions("@所有 check this", seats)) == 2

    dissent_tw = detect_dissent(
        [
            {"handle": "antigravity", "ok": True, "text": "I approve and recommend this."},
            {"handle": "codex", "ok": True, "text": "I reject this: critical bug and unsafe."},
        ],
        locale="zh-TW",
    )
    assert dissent_tw["detected"] is True
    assert "意見分歧" in dissent_tw["notes"][0]

    dissent_en = detect_dissent(
        [
            {"handle": "antigravity", "ok": True, "text": "I approve and recommend this."},
            {"handle": "codex", "ok": False, "text": ""},
        ],
        locale="en",
    )
    assert dissent_en["detected"] is True
    assert "Partial failure" in dissent_en["notes"][0]


@pytest.mark.parametrize(("locale", "catalog", "lists", "saved", "invalid", "applied"), [
    ("en", "Provider catalog loaded.",
     ["Listed worktrees.", "Listed workflows.", "Listed schedules."], "Uploaded attachment",
     "`base64_data` must contain valid Base64.", "Applied patch for @reviewer. Files changed: 2."),
    ("de", "Anbieterkatalog geladen.",
     ["Worktrees aufgelistet.", "Workflows aufgelistet.", "Zeitpläne aufgelistet."], "hochgeladen",
     "`base64_data` muss gültige Base64-Daten enthalten.", "Patch für @reviewer übernommen. Geänderte Dateien: 2."),
    ("zh-TW", "已載入供應商目錄。",
     ["已列出工作樹。", "已列出工作流程。", "已列出排程。"], "已上傳附件",
     "`base64_data` 必須是有效的 Base64 資料。", "已套用 @reviewer 的修補，共變更 2 個檔案。"),
])
def test_mcp_dispatch_receipts_follow_stored_locale(tmp_path, monkeypatch, locale, catalog, lists, saved, invalid, applied):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    subprocess.run(["git", "-c", "user.name=Concile", "-c", "user.email=test@concile.invalid",
                    "commit", "-q", "--allow-empty", "-m", "Fixture"], cwd=workspace, check=True)
    log = EventLog(tmp_path / "state" / "concile.db")
    orch = ConcileOrchestrator(event_log=log)
    monkeypatch.setattr(orch.catalog, "_get_providers", lambda force_refresh: {})
    server = ConcileServer(orch)
    room = log.create_room(title="Locale", workspace_path=str(workspace),
                           seat_configs=[{"handle": "reviewer", "provider": "hermes", "enabled": True}])
    room_id = room["room_id"]

    def call(tool="concile_app_dispatch", **args):
        reply = server.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                   "params": {"name": tool, "arguments": {"room_id": room_id, **args}}})
        return reply["result"]

    try:
        switched = call(action="set_locale", locale=locale)
        assert switched["structuredContent"]["locale"] == locale
        assert call("concile_app_catalog")["content"][0]["text"] == catalog
        for group, message in zip(("worktree", "workflow", "schedule"), lists):
            result = call(action=f"{group}_action", subaction="list")
            assert not result["isError"]
            assert result["content"][0]["text"] == message
            assert result["structuredContent"]["subaction"] == "list"
            assert result["structuredContent"]["result"] == []
        uploaded = call(action="upload_attachment", text="fixture", filename="note.txt")
        attachment = uploaded["structuredContent"]["attachment"]
        assert saved in uploaded["content"][0]["text"] and attachment["attachment_id"] in uploaded["content"][0]["text"]
        assert attachment["filename"] == "note.txt"
        rejected = call(action="upload_attachment", base64_data="%%%")
        assert rejected["isError"] and rejected["structuredContent"]["error"] == invalid

        def worktree(subaction, **payload):
            result = call(action="worktree_action", subaction=subaction, seat_handle="reviewer", payload=payload)
            assert not result["isError"], result["content"]
            return result

        tree = worktree("create")["structuredContent"]["result"]
        (Path(tree["worktree_path"]) / "file.txt").write_text("verified\n")
        (Path(tree["worktree_path"]) / "README.md").write_text("read me\n")
        preview = worktree("preview_patch")["structuredContent"]["result"]
        result = worktree("apply_patch", expected_base_commit=preview["base_commit"],
                          expected_patch_sha256=preview["patch_sha256"])
        assert result["content"][0]["text"] == applied
        assert result["structuredContent"]["result"]["applied"] and (workspace / "file.txt").read_text() == "verified\n"
    finally:
        orch.close()


def test_hermes_plugin_i18n_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONCILE_REPO_DIR", str(REPO_ROOT))
    monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path))
    spec = importlib.util.spec_from_file_location("concile_hermes_plugin_test", REPO_ROOT / "plugins" / "hermes" / "__init__.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    from concile.worker import WorkerServer

    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log)
    worker = WorkerServer(tmp_path, ConcileServer(orch))
    worker.start_background()
    monkeypatch.setattr(mod, "_health", lambda: {"ok": True})
    # A test must never launch a detached process on handshake or compatibility failure.
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("unexpected subprocess"))
    try:
        out_tw = mod._handle_concile_command("lang tw")
        assert "zh-TW" in out_tw
        assert "語言設定" in out_tw

        status_tw = mod._handle_concile_command("status")
        assert "語言：zh-TW" in status_tw

        out_en = mod._handle_concile_command("lang en")
        assert "Concile language set to `en`" in out_en

        bad = mod._handle_concile_command("lang xyz")
        assert "Unsupported language" in bad
        assert log.get_locale() == "en"

        from types import SimpleNamespace
        from concile.worker import WorkerClient, WorkerError

        registered = {}
        mod.register(SimpleNamespace(register_command=lambda *a, **kw: None,
                                     register_tool=lambda **kw: registered.update({kw["name"]: kw["handler"]})))
        monkeypatch.setattr(mod, "_ensure_http_server", lambda loc: (True, mod.CONCILE_URL))
        monkeypatch.setattr(mod, "_open_authenticated_browser", lambda: True)
        sent = []
        real_call = WorkerClient.call
        def lose_first_ack(client, method, params=None, **kw):
            reply = real_call(client, method, params, **kw)
            if method == "tools/call":
                sent.append(params["arguments"])
                if len(sent) == 1:
                    raise WorkerError("simulated lost ACK")
            return reply
        monkeypatch.setattr(WorkerClient, "call", lose_first_ack)
        assert json.loads(registered["concile_open"]({"locale": "de"}))["ok"]
        assert [a["action"] for a in sent] == ["set_locale", "request_status"]
        assert sent[0]["client_request_id"] == sent[1]["client_request_id"]
        assert log.get_locale() == "de"

        worker.protocol_version += 1
        assert "nicht bestätigen" in mod._handle_concile_command("lang en")
        assert not json.loads(registered["concile_open"]({"locale": "en"}))["ok"]
        assert log.get_locale() == "de"
    finally:
        worker.stop()
        orch.close()
        log.close()


def test_ui_i18n_and_markdown_localization_via_node() -> None:
    ui_dir = REPO_ROOT / "ui"
    if not (ui_dir / "node_modules").is_dir():
        pytest.skip("ui/node_modules not installed")

    script = r"""
import assert from 'node:assert/strict';
import esbuild from 'esbuild';
import path from 'node:path';

const built = await esbuild.build({
  stdin: {
    contents: `
      export * as i18n from './src/i18n.ts';
      export { renderMarkdownHtml } from './src/markdown.ts';
    `,
    resolveDir: process.cwd(),
    loader: 'ts',
  },
  bundle: true,
  format: 'esm',
  platform: 'node',
  write: false,
});

const dataUrl = 'data:text/javascript;base64,' + Buffer.from(built.outputFiles[0].text, 'utf8').toString('base64');
const { i18n, renderMarkdownHtml } = await import(dataUrl);

assert.equal(i18n.normalizeLocale('tw'), 'zh-TW');
assert.equal(i18n.normalizeLocale('zh-Hant-TW'), 'zh-TW');
assert.equal(i18n.normalizeLocale('en-US'), 'en');
assert.equal(i18n.normalizeLocale('de-AT'), 'de');

i18n.setLocale('en', false);
assert.equal(i18n.t('composer.send'), 'Send');
assert.equal(i18n.t('sidebar.archiveCount', { count: 3 }), 'Archive (3)');
assert.match(renderMarkdownHtml('![](https://example.com/a.png)'), /Image/);

i18n.setLocale('zh-TW', false);
assert.equal(i18n.t('composer.send'), '傳送');
assert.equal(i18n.t('sidebar.archiveCount', { count: 3 }), '封存（3）');
assert.match(renderMarkdownHtml('![](https://example.com/a.png)'), /圖片/);
const logSrc = Array.from({ length: 6 }, (_, i) => `Analyzed file_${i}.py`).join('\n');
assert.match(renderMarkdownHtml(logSrc), /貼上的操作紀錄（共 6 步）/);

i18n.setLocale('de', false);
assert.equal(i18n.t('composer.send'), 'Senden');
assert.match(renderMarkdownHtml('![](https://example.com/a.png)'), /Bild/);

console.log('UI_I18N_OK');
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=str(ui_dir),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"Node UI i18n test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "UI_I18N_OK" in proc.stdout

    # A new room asks the backend for per-provider defaults, even when the previous room was privileged.
    ui_ts_all = "\n".join(
        p.read_text(encoding="utf-8")
        for p in sorted((ui_dir / "src").glob("*.ts"))
    )
    create_room = ui_ts_all.split("async function createConversationInProject(", 1)[1].split("\n}", 1)[0]
    assert "action: 'create_room'" in create_room and "access_mode:" not in create_room
    assert "Safe Mode (Read-Only)" not in (ui_dir / "src" / "i18n.ts").read_text(encoding="utf-8")


@pytest.mark.parametrize(("locale", "worktree", "rewind"), [
    ("de", "Aktive Worktrees", "Dateiwiederherstellung"),
    ("en", "Active worktrees", "File restore available"),
    ("zh-TW", "使用中的工作樹", "可還原檔案"),
])
def test_persisted_slash_events_use_room_locale(tmp_path, locale, worktree, rewind):
    log = EventLog(tmp_path / "locale.db")
    orch = ConcileOrchestrator(event_log=log)
    try:
        log.set_locale(locale)
        room = log.ensure_room()
        for prompt, expected in [("/worktree status", worktree), ("/rewind", rewind)]:
            result = orch.send_message(SendRequest(room_id=room["room_id"], prompt=prompt))
            events = log.list_events(room["room_id"])
            assert any(e["event_id"] == result["question_event_id"] and expected in e["content"] for e in events)
    finally:
        orch.close()


def test_hermes_bootstrap_only_goes_to_browser_stdin(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from plugins import hermes

    marker = "fixture_session_launch_only"
    session = SimpleNamespace(handshake=lambda **kw: {"http_url": hermes.CONCILE_URL, "boot_id": "boot"},
                              call=lambda *args, **kw: {"capability": marker, "boot_id": "boot"})
    monkeypatch.setattr(hermes, "_load_worker_mod", lambda: SimpleNamespace(WorkerClient=lambda d: session))
    monkeypatch.setattr(hermes, "_ensure_http_server", lambda loc: (True, hermes.CONCILE_URL))
    monkeypatch.setattr(hermes, "CONCILE_DATA_DIR", tmp_path)
    monkeypatch.setattr(hermes.sys, "platform", "darwin")
    launches = []
    def launch(argv, **options):
        assert marker not in repr(argv)
        launches.append(options["input"])
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(hermes.subprocess, "run", launch)
    tools = {}
    hermes.register(SimpleNamespace(register_command=lambda *a, **kw: None,
                                    register_tool=lambda **kw: tools.update({kw["name"]: kw["handler"]})))
    results = [hermes._handle_concile_command(arg) for arg in ("", "open")]
    results.append(tools["concile_open"]({}))
    assert len(launches) == 3
    assert all(url.endswith(marker.encode()) for url in launches)
    assert all(marker not in result and "#cap=" not in result for result in results)
    session.handshake = lambda **kw: {"http_url": "different", "boot_id": "boot"}
    assert not json.loads(tools["concile_open"]({}))["ok"]
    assert len(launches) == 3
