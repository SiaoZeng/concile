"""Regression tests for provider-adapter hardening (review findings F01-F33).

Hermetic: every provider CLI is replaced by a tiny fake script or monkeypatched seam.
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from concile.acp_adapter import AcpAdapter
from concile.agy_adapter import AgyAdapter, _AgyBrainMonitor
from concile.claude_adapter import ClaudeCodeAdapter
from concile.codex_adapter import CodexAppServerClient, run_codex_exec_fallback
from concile.i18n import _MESSAGES, t
from concile.pi_adapter import PiAdapter
from concile.proc_utils import (
    is_safe_external_id,
    popen_group_kwargs,
    reap_after_stream,
    terminate_tree,
    validate_resume_id,
)
from concile.redaction import (
    SessionResumeError,
    TurnExecutionError,
    TurnTimeoutError,
)

posix_only = pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX-only")


def _write_exec(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return path


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_dead(pid: int, timeout: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _pid_alive(pid)


def _spawn_leader_with_orphan() -> "tuple[subprocess.Popen[str], int]":
    """Group leader prints a background grandchild's pid and exits immediately."""
    proc = subprocess.Popen(
        ["/bin/sh", "-c", "sleep 30 >/dev/null 2>&1 & echo $!"],
        stdout=subprocess.PIPE,
        text=True,
        **popen_group_kwargs(),
    )
    assert proc.stdout is not None
    grandchild = int(proc.stdout.readline().strip())
    proc.wait(timeout=5)
    return proc, grandchild


# ---------------------------------------------------------------------------------------------
# F01: process-group reaping after the leader exited
# ---------------------------------------------------------------------------------------------


@posix_only
def test_terminate_tree_kills_group_after_leader_exited():
    proc, grandchild = _spawn_leader_with_orphan()
    try:
        assert proc.poll() is not None and _pid_alive(grandchild)
        assert terminate_tree(proc, grace=1.0, wait=True) is True
        assert _wait_dead(grandchild), "orphaned group member survived terminate_tree after leader exit"
        # Group is gone now: a second call is a cheap no-op.
        assert terminate_tree(proc, grace=0.2, wait=True) is False
    finally:
        try:
            os.kill(grandchild, 9)
        except OSError:
            pass


@posix_only
def test_reap_after_stream_reaps_leftover_group_members():
    proc, grandchild = _spawn_leader_with_orphan()
    try:
        assert reap_after_stream(proc, timeout=5) == 0
        assert _wait_dead(grandchild), "reap_after_stream left a background group member running"
    finally:
        try:
            os.kill(grandchild, 9)
        except OSError:
            pass


@posix_only
def test_terminate_tree_never_guesses_pgid_for_foreign_handles():
    victim = subprocess.Popen(["sleep", "30"], **popen_group_kwargs())
    try:
        class _FakeProc:
            pid = victim.pid
            returncode = 0

            def poll(self) -> int:
                return 0

        assert terminate_tree(_FakeProc(), grace=0.2, wait=True) is False  # type: ignore[arg-type]
        time.sleep(0.1)
        assert victim.poll() is None, "terminate_tree must not killpg a pid it never supervised"
    finally:
        victim.kill()
        victim.wait(timeout=5)


@posix_only
def test_terminate_tree_live_leader_still_kills_grandchildren():
    proc = subprocess.Popen(
        ["/bin/sh", "-c", "sleep 30 & echo $!; wait"],
        stdout=subprocess.PIPE,
        text=True,
        **popen_group_kwargs(),
    )
    assert proc.stdout is not None
    grandchild = int(proc.stdout.readline().strip())
    assert terminate_tree(proc, grace=1.0, wait=True) is True
    assert proc.poll() is not None
    assert _wait_dead(grandchild)


# ---------------------------------------------------------------------------------------------
# F06 / F08 / F09: Codex app-server robustness
# ---------------------------------------------------------------------------------------------


def test_codex_reader_survives_malformed_message():
    client = CodexAppServerClient(codex_bin="/bin/true")
    script = (
        "import json, sys, time\n"
        "print(json.dumps({'id': [1, 2], 'result': {}}), flush=True)\n"  # unhashable id -> TypeError
        "print(json.dumps({'id': 7, 'result': {'turn': 'not-a-dict'}}), flush=True)\n"
        "print(json.dumps({'id': 8, 'result': {'ok': True}}), flush=True)\n"
        "time.sleep(0.5)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
    ev7, box7 = threading.Event(), {"method": "turn/start", "thread_id": None}
    ev8, box8 = threading.Event(), {"method": "x", "thread_id": None}
    with client._state_lock:
        client._proc = proc
        client._pending[7] = (ev7, box7)
        client._pending[8] = (ev8, box8)
    reader = threading.Thread(target=client._reader_loop, args=(proc,), daemon=True)
    reader.start()
    try:
        assert ev7.wait(5) and ev8.wait(5)
        assert "error" not in box7 and box7["result"] == {"turn": "not-a-dict"}
        assert "error" not in box8 and box8["result"] == {"ok": True}
    finally:
        reader.join(5)
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)


def test_codex_compact_after_threadless_resume(monkeypatch):
    client = CodexAppServerClient(codex_bin="/bin/true")
    monkeypatch.setattr(client, "connect", lambda: "app_server")
    calls: List[str] = []

    def fake_request(method: str, params: Dict[str, Any], timeout: float = 30.0) -> Dict[str, Any]:
        calls.append(method)
        if method == "thread/resume":
            return {"model": "gpt-test"}  # no `thread` object at all (F08)
        if method == "thread/compact/start":
            tid = params["threadId"]

            def _emit() -> None:
                time.sleep(0.05)
                client._handle_incoming({"method": "turn/started", "params": {"threadId": tid, "turnId": "t1"}})
                client._handle_incoming({"method": "item/completed", "params": {
                    "threadId": tid, "turnId": "t1", "item": {"type": "contextCompaction"}}})
                client._handle_incoming({"method": "turn/completed", "params": {
                    "threadId": tid, "turnId": "t1", "turn": {"id": "t1", "status": "completed"}}})

            threading.Thread(target=_emit, daemon=True).start()
            return {}
        raise AssertionError(f"unexpected {method}")

    monkeypatch.setattr(client, "_request", fake_request)
    res = client.run_turn(
        "/compact", thread_id="th_1", sandbox="danger-full-access",
        slash_command={"name": "compact"}, timeout=10, idle_timeout=10,
    )
    assert res["thread_id"] == "th_1"
    assert res["response"] == t("codex.compact_done")
    assert calls == ["thread/resume", "thread/compact/start"]


def test_codex_restore_failure_keeps_original_ack_lost_error(monkeypatch):
    client = CodexAppServerClient(codex_bin="/bin/true", approval_bridge_enabled=True)
    monkeypatch.setattr(client, "connect", lambda: "app_server")
    monkeypatch.setattr(client, "supports_structured_interview", lambda: True)
    settings_calls: List[Dict[str, Any]] = []

    def fake_request(method: str, params: Dict[str, Any], timeout: float = 30.0) -> Dict[str, Any]:
        if method == "thread/resume":
            return {"model": "gpt-test", "thread": {"id": "th_2"},
                    "collaborationMode": {"mode": "default", "settings": {"model": "gpt-test"}}}
        if method == "thread/settings/update":
            settings_calls.append(params)
            if len(settings_calls) > 1:
                raise RuntimeError("restore transport dropped")
            return {}
        if method == "turn/start":
            raise RuntimeError("turn/start ack lost")
        raise AssertionError(f"unexpected {method}")

    monkeypatch.setattr(client, "_request", fake_request)
    with pytest.raises(TurnExecutionError) as exc_info:
        client.run_turn(
            "interview me", thread_id="th_2", sandbox="danger-full-access",
            slash_command={"name": "grill-me"}, on_server_request=lambda req: {},
            timeout=10, idle_timeout=10,
        )
    assert "turn/start" in str(exc_info.value) and "ACK lost" in str(exc_info.value)
    assert exc_info.value.outcome_unknown is True
    assert len(settings_calls) == 2  # restore was still attempted


# ---------------------------------------------------------------------------------------------
# F04 / F05: Pi client ownership
# ---------------------------------------------------------------------------------------------

FAKE_PI = r"""
import json, os, sys, threading, time
PID_LOG = os.environ.get("FAKE_PI_PID_LOG", "")
MODE = os.environ.get("FAKE_PI_MODE", "")
GATE = os.environ.get("FAKE_PI_GATE", "")
if PID_LOG:
    with open(PID_LOG, "a", encoding="utf-8") as fh:
        fh.write(f"{os.getpid()}\n")
args = sys.argv[1:]
sid = args[args.index("--session") + 1] if "--session" in args else "pi_sess_h"
lock = threading.Lock()

def send(obj):
    with lock:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()

def run(prompt):
    send({"type": "agent_start"})
    send({"type": "turn_start"})
    if "HOLD" in prompt:
        for _ in range(300):
            if GATE and os.path.exists(GATE):
                break
            time.sleep(0.02)
    text = "ok:" + prompt
    send({"type": "message_update", "usage": {}, "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0, "delta": text}})
    send({"type": "turn_end", "message": {"role": "assistant", "content": [{"type": "text", "text": text}], "stopReason": "stop"}, "toolResults": []})
    send({"type": "agent_end", "messages": [], "willRetry": False})
    send({"type": "agent_settled", "aborted": False})

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    cmd = json.loads(raw)
    cid, ctype = cmd.get("id"), cmd.get("type")
    if ctype == "get_state":
        if MODE == "state_fail":
            send({"id": cid, "type": "response", "command": "get_state", "success": False, "error": "state exploded"})
            continue
        data = {"model": {"id": "m", "name": "m", "provider": "p"}, "thinkingLevel": "medium", "isStreaming": False}
        if MODE != "no_sid":
            data["sessionId"] = sid
            data["sessionFile"] = "/tmp/fake_pi.jsonl"
        send({"id": cid, "type": "response", "command": "get_state", "success": True, "data": data})
    elif ctype == "prompt":
        send({"id": cid, "type": "response", "command": "prompt", "success": True, "data": {"disposition": "started"}})
        threading.Thread(target=run, args=(cmd.get("message", ""),), daemon=True).start()
    else:
        send({"id": cid, "type": "response", "command": ctype, "success": True})
"""


def _pids(log: Path) -> List[int]:
    if not log.exists():
        return []
    return [int(x) for x in log.read_text(encoding="utf-8").split()]


@pytest.mark.parametrize("mode", ["state_fail", "no_sid"])
def test_pi_closes_clients_that_never_bound(tmp_path, mode):
    fake = _write_exec(tmp_path / "fake_pi", FAKE_PI)
    pid_log = tmp_path / "pids.txt"
    adapter = PiAdapter(pi_bin=str(fake), env={"FAKE_PI_PID_LOG": str(pid_log), "FAKE_PI_MODE": mode})
    try:
        if mode == "state_fail":
            with pytest.raises(Exception):
                adapter.run_turn("hello", run_key="room:pi", workspace_path=str(tmp_path), timeout=10)
        else:
            res = adapter.run_turn("hello", run_key="room:pi", workspace_path=str(tmp_path), timeout=10)
            assert res["response"] == "ok:hello" and res["session_id"] == ""
        pids = _pids(pid_log)
        assert len(pids) == 1
        assert _wait_dead(pids[0]), f"`pi --mode rpc` leaked after an unbound turn ({mode})"
        assert adapter.health()["warm_sessions"] == 0
    finally:
        adapter.close()


def test_pi_rejects_concurrent_turn_on_same_warm_session(tmp_path):
    fake = _write_exec(tmp_path / "fake_pi", FAKE_PI)
    gate = tmp_path / "gate"
    adapter = PiAdapter(pi_bin=str(fake), env={"FAKE_PI_GATE": str(gate)})
    try:
        first = adapter.run_turn("warmup", run_key="room:pi", workspace_path=str(tmp_path), timeout=10)
        sid = first["session_id"]
        assert sid == "pi_sess_h"
        box: Dict[str, Any] = {}

        def _hold() -> None:
            try:
                box["res"] = adapter.run_turn("HOLD", run_key="room:pi", session_id=sid,
                                              workspace_path=str(tmp_path), timeout=10)
            except Exception as exc:  # pragma: no cover - surfaced by the assertion below  # noqa: BLE001 - surfaced to the test thread
                box["err"] = exc

        holder = threading.Thread(target=_hold, daemon=True)
        holder.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not adapter._active_by_session.get(sid):
            time.sleep(0.02)
        with pytest.raises(RuntimeError) as exc_info:
            adapter.run_turn("second", run_key="room:pi2", session_id=sid,
                             workspace_path=str(tmp_path), timeout=10)
        assert str(exc_info.value) == t("provider.turn_already_active", provider="Pi")
        gate.write_text("go", encoding="utf-8")
        holder.join(10)
        assert "err" not in box and box["res"]["response"] == "ok:HOLD"
        # After the turn finished, the warm client is reusable again.
        again = adapter.run_turn("after", run_key="room:pi", session_id=sid, workspace_path=str(tmp_path), timeout=10)
        assert again["response"] == "ok:after"
    finally:
        adapter.close()


# ---------------------------------------------------------------------------------------------
# F24 / F25 / F07: Antigravity
# ---------------------------------------------------------------------------------------------


def test_agy_run_acp_turn_defaults_fail_closed():
    assert inspect.signature(AgyAdapter.run_acp_turn).parameters["access_mode"].default == "read-only"


def test_agy_run_acp_turn_rejects_second_turn_on_same_key(tmp_path):
    adapter = AgyAdapter(agy_bin="/bin/true", brain_root=tmp_path / "brain")
    adapter._acp_active_sessions["room:agy"] = "sess_running"
    with pytest.raises(RuntimeError) as exc_info:
        adapter.run_acp_turn("hi", run_key="room:agy", access_mode="turbo", timeout=5)
    assert str(exc_info.value) == t("provider.turn_already_active", provider="Antigravity")
    # The running turn's bookkeeping is untouched (steer/cancel keep working).
    assert adapter._acp_active_sessions["room:agy"] == "sess_running"


def test_agy_cold_path_refuses_oversized_argv_prompt(tmp_path):
    marker = tmp_path / "spawned"
    fake = _write_exec(tmp_path / "fake_agy", f"open({str(marker)!r}, 'w').write('x')\n")
    adapter = AgyAdapter(agy_bin=str(fake), brain_root=tmp_path / "brain")
    with pytest.raises(TurnExecutionError) as exc_info:
        adapter.run_turn("x" * (101 * 1024), workspace_path=str(tmp_path), access_mode="read-only", timeout=5)
    assert exc_info.value.outcome_unknown is False
    assert "KiB" in str(exc_info.value)
    assert not marker.exists(), "oversized prompt must be rejected before any agy subprocess starts"


# ---------------------------------------------------------------------------------------------
# F23: ACP timeout teardown is serialized with connect()
# ---------------------------------------------------------------------------------------------

FAKE_ACP = r"""
import json, sys, time
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    method, mid = msg.get("method"), msg.get("id")
    if method == "initialize":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": 1, "agentCapabilities": {}, "agentInfo": {"name": "fake"}, "authMethods": []}}) + "\n")
    elif method == "session/new":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "s1"}}) + "\n")
    elif method == "session/prompt":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "s1",
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "PARTIAL"}}}}) + "\n")
    sys.stdout.flush()
"""


def test_acp_timeout_teardown_takes_connect_lock(tmp_path):
    fake = _write_exec(tmp_path / "fake_acp", FAKE_ACP)
    adapter = AcpAdapter("opencode", command=[str(fake)])
    client = adapter._client
    streaming = threading.Event()
    box: Dict[str, Any] = {}

    def _turn() -> None:
        try:
            adapter.run_turn("hang", access_mode="full-access", workspace_path=str(tmp_path),
                             timeout=1, idle_timeout=1, on_delta=lambda *_: streaming.set())
        except Exception as exc:  # noqa: BLE001 - surfaced to the test thread
            box["err"] = exc

    worker = threading.Thread(target=_turn, daemon=True)
    try:
        worker.start()
        assert streaming.wait(10)
        with client._connect_lock:
            time.sleep(2.0)  # the idle deadline (1 s) expires while a "reconnect" holds the lock
            assert worker.is_alive(), "timeout teardown must wait for an in-flight connect()"
        worker.join(10)
        assert isinstance(box.get("err"), TurnTimeoutError)
        assert box["err"].partial_text == "PARTIAL"
        assert str(box["err"]) in (
            t("provider.timeout_idle", provider="ACP (opencode)", idle=1),
            t("provider.timeout_total", provider="ACP (opencode)", timeout=1),
        )
        assert not client.is_connected()
    finally:
        adapter.close()


# ---------------------------------------------------------------------------------------------
# F11 / F12: i18n
# ---------------------------------------------------------------------------------------------


def test_new_adapter_i18n_keys_exist_in_all_locales_with_same_placeholders():
    import string

    keys = [
        "error.session_not_found", "error.session_id_invalid", "provider.timeout_total",
        "provider.timeout_idle", "provider.cancelled", "provider.turn_already_active",
        "provider.transports_busy", "policy.blocked_mode", "agy.prompt_too_large",
    ]

    def fields(s: str) -> set:
        return {f for _, f, _, _ in string.Formatter().parse(s) if f}

    for key in keys:
        en = _MESSAGES["en"][key]
        for loc in ("de", "zh-TW"):
            assert fields(_MESSAGES[loc][key]) == fields(en), (key, loc)


def test_no_hardcoded_german_session_errors_left():
    for name in ("agy_adapter", "claude_adapter", "codex_adapter", "hermes_adapter", "pi_adapter", "acp_adapter"):
        src = (REPO_ROOT / "concile" / f"{name}.py").read_text(encoding="utf-8")
        assert "nicht mehr auffindbar" not in src, name


def test_session_not_found_message_is_localized():
    assert t("error.session_not_found", "en", provider="Claude", id="abc", detail="gone").startswith("Claude session abc")
    assert "nicht mehr auffindbar" in t("error.session_not_found", "de", provider="Claude", id="abc", detail="gone")


# ---------------------------------------------------------------------------------------------
# F33: external session ids never reach argv / path joins unvalidated
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["--dangerously-skip-permissions", "-x", "../etc", "a/b", "a\\b", "..", "a b", "x\x00y"])
def test_validate_resume_id_rejects_flag_and_path_like_ids(bad):
    assert not is_safe_external_id(bad)
    with pytest.raises(SessionResumeError):
        validate_resume_id(bad, "Test")


@pytest.mark.parametrize("good", ["3f2a9c1e-1b2c-4d5e-8f90-123456789abc", "pi_sess_001", "thr:abc.1", "20250101_120000_ab12"])
def test_validate_resume_id_accepts_real_ids(good):
    assert validate_resume_id(good, "Test") == good
    assert validate_resume_id("", "Test") == ""
    assert validate_resume_id(None, "Test") == ""


def test_claude_refuses_flag_like_resume_id_before_spawn(tmp_path):
    marker = tmp_path / "spawned"
    fake = _write_exec(tmp_path / "fake_claude", f"open({str(marker)!r}, 'w').write('x')\n")
    adapter = ClaudeCodeAdapter(claude_bin=str(fake))
    with pytest.raises(SessionResumeError):
        adapter.run_turn("hi", session_id="--dangerously-skip-permissions", workspace_path=str(tmp_path),
                         access_mode="read-only", timeout=5)
    assert not marker.exists()


def test_agy_and_codex_exec_refuse_flag_like_resume_ids(tmp_path):
    marker = tmp_path / "spawned"
    fake = _write_exec(tmp_path / "fake_cli", f"open({str(marker)!r}, 'w').write('x')\n")
    agy = AgyAdapter(agy_bin=str(fake), brain_root=tmp_path / "brain")
    with pytest.raises(SessionResumeError):
        agy.run_turn("hi", conversation_id="-rf", workspace_path=str(tmp_path), access_mode="read-only", timeout=5)
    with pytest.raises(SessionResumeError):
        run_codex_exec_fallback("hi", codex_bin=str(fake), thread_id="../x", sandbox="danger-full-access", timeout=5)
    assert not marker.exists()
    monitor = _AgyBrainMonitor(tmp_path / "brain", initial_cid="", locale="en")
    assert monitor._sysgen_dir("../../outside").parent.name == ".concile-invalid-cid"
    assert monitor._sysgen_dir("abc-123") == tmp_path / "brain" / "abc-123" / ".system_generated"


# ---------------------------------------------------------------------------------------------
# F29: Hermes plugin `concile_open` tool uses the URL the worker reported
# ---------------------------------------------------------------------------------------------


def test_hermes_plugin_tool_open_uses_reported_url(tmp_path, monkeypatch):
    monkeypatch.setenv("CONCILE_REPO_DIR", str(REPO_ROOT))
    monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path))
    spec = importlib.util.spec_from_file_location("concile_hermes_plugin_f29", REPO_ROOT / "plugins" / "hermes" / "__init__.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    from types import SimpleNamespace

    registered: Dict[str, Any] = {}
    mod.register(SimpleNamespace(register_command=lambda *a, **kw: None,
                                 register_tool=lambda **kw: registered.update({kw["name"]: kw["handler"]})))
    foreign = "http://127.0.0.1:49999"
    assert foreign != mod.CONCILE_URL
    opened: List[Any] = []
    monkeypatch.setattr(mod, "_ensure_http_server", lambda loc: (True, foreign))
    monkeypatch.setattr(mod, "_open_authenticated_browser", lambda target_url=None: opened.append(target_url) or True)
    out = json.loads(registered["concile_open"]({}))
    assert out["ok"] is True and out["url"] == foreign
    assert opened == [foreign]

    monkeypatch.setattr(mod, "_open_authenticated_browser", lambda target_url=None: False)
    failed = json.loads(registered["concile_open"]({}))
    assert failed["ok"] is False and failed["url"] == ""
