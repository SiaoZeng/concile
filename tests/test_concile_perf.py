"""Regression tests for the v0.4.1 performance & robustness refactor.

Covers: linear-time redaction, pooled SQLite access with coalesced streaming writes, change tokens
and long-poll, compact/unchanged state polls, parallel + stale-while-revalidate provider catalog,
race-free and cross-process Stop, process-tree termination, HTTP keep-alive/ETag/guards, the
Hermes plugin port handling, and XSS hardening of the streaming Markdown renderer.
"""

from __future__ import annotations

import http.client
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import concile_server
from concile.dispatch_models import SendRequest
from concile import event_log as event_log_mod
from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator
from concile.proc_utils import popen_group_kwargs, terminate_tree
from concile.redaction import clear_redaction_cache, redact_text


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _QuietAdapter:
    def __init__(self, delay: float = 0.0, models=None):
        self.delay = delay
        self.calls = []
        self.models = models if models is not None else [{"id": "m1", "displayName": "M1", "defaultEffort": "high", "efforts": ["high"]}]

    def is_available(self):
        return True

    def list_models(self, force_refresh=False):
        self.calls.append(force_refresh)
        time.sleep(self.delay)
        return list(self.models)

    def cancel(self, key):
        return False

    def close(self):
        pass


class _QuietHermes(_QuietAdapter):
    def list_models(self):  # Hermes adapter has no force_refresh kwarg
        self.calls.append(False)
        time.sleep(self.delay)
        return [{"id": "", "profile": "default", "displayName": "Hermes Default", "defaultEffort": "medium", "efforts": ["medium"]}]

    def list_seats(self):
        return [{"handle": "hermes", "target": "default", "model": "", "available": True}]


# --------------------------------------------------------------------------- redaction


def test_redaction_is_linear_on_long_word_runs_and_still_redacts():
    clear_redaction_cache()
    blob = "x" * 200_000
    t0 = time.monotonic()
    assert redact_text(blob) == blob
    assert time.monotonic() - t0 < 1.0  # was O(n²): ~7 s for only 23 KB before the fix

    sample_env = "GITHUB_TOKEN=" + "abcdefghijklmnop1234"
    out = redact_text(f"prefix {sample_env} suffix " + "y" * 400)
    assert "abcdefghijklmnop1234" not in out
    assert "GITHUB_TOKEN=<REDACTED>" in out
    val = "sk123456" + "7890abc"
    assert redact_text(f"my_api_key: '{val}'") == "my_api_key: '<REDACTED>'"
    # Memoised result is identical on repeated calls.
    long_text = "secret_token=abcdefgh123 " + "z" * 1000
    assert redact_text(long_text) == redact_text(long_text)
    assert "abcdefgh123" not in redact_text(long_text)


# --------------------------------------------------------------------------- event log


def test_event_log_pools_connections_and_migrates_idempotently(tmp_path):
    db = tmp_path / "concile.db"
    log = EventLog(db_path=db)
    room = log.ensure_room(title="Pool", workspace_path=str(tmp_path))

    def _reader():
        for _ in range(60):
            log.list_rooms()
            log.list_events(room["room_id"])

    threads = [threading.Thread(target=_reader) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(log._idle) <= event_log_mod._POOL_MAX_IDLE
    assert len(log._open_conns) <= event_log_mod._POOL_MAX_IDLE + 6

    # Re-opening the same DB re-runs migrations without errors and keeps data.
    log2 = EventLog(db_path=db)
    assert log2.get_room(room["room_id"])["title"] == "Pool"
    import sqlite3

    con = sqlite3.connect(str(db))
    cols = {r[1] for r in con.execute("PRAGMA table_info(runs)").fetchall()}
    idx = {r[1] for r in con.execute("PRAGMA index_list(runs)").fetchall()}
    con.close()
    assert {"owner_pid", "cancel_requested"} <= cols
    assert "idx_runs_running" in idx
    log.close()
    log2.close()


def test_streaming_seat_updates_are_coalesced_but_visible_instantly(tmp_path):
    db = tmp_path / "concile.db"
    log = EventLog(db_path=db)
    peer = EventLog(db_path=db)  # simulates another host process on the shared DB
    room = log.ensure_room(title="Stream", workspace_path=str(tmp_path))
    run = log.create_run(
        room_id=room["room_id"], round_id="rnd1", mode="chat", prompt_preview="hi", seat_configs=room["seat_configs"][:1]
    )
    handle = room["seat_configs"][0]["handle"]
    log.coalescer.update_seat(run["run_id"], handle, {"status": "running", "partial_text": ""})

    writes = []
    orig_write = log._write

    def _counting_write():
        writes.append(1)
        return orig_write()

    log._write = _counting_write  # type: ignore[method-assign]
    text = ""
    for i in range(200):
        text += f"tok{i} "
        log.coalescer.update_seat(run["run_id"], handle, {"status": "streaming", "partial_text": text})
        # Same-process readers see every delta immediately (in-memory overlay).
        assert log.get_run(run["run_id"])["seat_states"][handle]["partial_text"] == text
    assert len(writes) <= 5, f"expected coalesced flushes, got {len(writes)} transactions for 200 deltas"

    # Peer processes catch up within ~one flush interval.
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if peer.get_run(run["run_id"])["seat_states"][handle]["partial_text"] == text:
            break
        time.sleep(0.05)
    else:
        raise AssertionError("peer never observed flushed streaming state")

    # Secrets in partials never reach storage/egress.
    log.coalescer.update_seat(run["run_id"], handle, {"status": "streaming", "partial_text": text + " password=hunter2hunter2"})
    assert "hunter2hunter2" not in log.get_run(run["run_id"])["seat_states"][handle]["partial_text"]

    log.coalescer.update_seat(run["run_id"], handle, {"status": "completed", "partial_text": "final answer"})
    log.finish_run(run["run_id"], status="completed")
    fin = peer.get_run(run["run_id"])
    assert fin["status"] == "completed"
    assert fin["seat_states"][handle]["status"] == "completed"
    assert fin["seat_states"][handle]["partial_text"] == "final answer"
    assert not log.coalescer.is_live(run["run_id"])
    log.close()
    peer.close()


def test_change_token_and_long_poll_wakeups(tmp_path):
    db = tmp_path / "concile.db"
    log = EventLog(db_path=db)
    peer = EventLog(db_path=db)
    room = log.ensure_room(title="Tok")
    t1 = log.change_token()
    assert log.change_token() == t1  # stable while nothing changes

    peer.append_event(room["room_id"], author_seat="user", kind="question", content="from peer")
    assert log.change_token() != t1  # commit by another connection/process is detected

    # Long-poll wakes quickly on a local write and times out when idle.
    tok = log.change_token()
    threading.Timer(0.15, lambda: log.append_event(room["room_id"], author_seat="user", kind="question", content="local")).start()
    t0 = time.monotonic()
    new_tok = log.wait_for_change(tok, 5.0)
    assert new_tok != tok and time.monotonic() - t0 < 2.0

    idle_tok = log.change_token()
    t0 = time.monotonic()
    assert log.wait_for_change(idle_tok, 0.4) == idle_tok
    assert 0.3 <= time.monotonic() - t0 < 2.0
    log.close()
    peer.close()


# --------------------------------------------------------------------------- server state polls


def _call(srv, name, args):
    reply = srv.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
    assert reply["result"]["isError"] is False, reply
    return reply["result"]["structuredContent"]


def test_compact_poll_limits_seat_decoding_to_selected_room(tmp_path, monkeypatch):
    log = EventLog(db_path=tmp_path / "sidebar.db")
    orch = ConcileOrchestrator(event_log=log)
    srv = concile_server.ConcileServer(orch)
    try:
        selected = log.create_room(title="Active", workspace_path=str(tmp_path))
        other = log.create_room(title="Another", layout="split", workspace_path=str(tmp_path))
        rid, oid = selected["room_id"], other["room_id"]
        log.set_room_flags(oid, pinned=True, unread=True)
        decoded = []
        decode = log._row_to_room

        def tracked(row, *, has_running=False):
            decoded.append(row["room_id"])
            return decode(row, has_running=has_running)

        monkeypatch.setattr(log, "_row_to_room", tracked)
        args = {"room_id": rid, "compact": True}
        compact = _call(srv, "concile_app_state", args)
        assert rid in decoded and oid not in decoded
        full = _call(srv, "concile_app_state", {"room_id": rid})
        assert compact["room"] == full["room"] and compact["room"]["seat_configs"]
        summary, complete = compact["rooms"][0], full["rooms"][0]
        assert summary["room_id"] == oid and complete["seat_configs"]
        fields = {"room_id", "title", "workspace_path", "layout", "updated_at", "pinned", "unread",
                  "archived", "has_running", "worktree_enabled", "primary_writer"}
        assert summary == {key: complete[key] for key in fields}
        assert "rooms" not in _call(srv, "concile_app_state", dict(args, known_rooms_hash=compact["rooms_hash"]))
        log.set_room_flags(oid, unread=False)
        changed = _call(srv, "concile_app_state", dict(args, known_rooms_hash=compact["rooms_hash"]))
        assert changed["rooms"][0]["unread"] is False
        switched = _call(srv, "concile_app_state", dict(args, room_id=oid))
        assert switched["room"]["seat_configs"] == complete["seat_configs"]
        assert switched["room"]["layout"] == "split"
    finally:
        orch.close()
        log.close()


def test_state_poll_versions_unchanged_long_poll_compact_and_rooms_hash(tmp_path):
    log = EventLog(db_path=tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log, agy=_QuietAdapter(), codex=_QuietAdapter(), claude=_QuietAdapter(), hermes=_QuietHermes())
    srv = concile_server.ConcileServer(orch)
    try:
        room = log.ensure_room(title="Poll", workspace_path=str(tmp_path))
        rid = room["room_id"]
        log.append_event(rid, author_seat="user", kind="question", content="hello")

        # Legacy call shape is unchanged (plus additive fields).
        legacy = _call(srv, "concile_app_state", {"room_id": rid})
        assert legacy["room"]["room_id"] == rid and "unchanged" not in legacy
        assert isinstance(legacy["rooms"], list) and legacy["events"][-1]["content"] == "hello"
        assert legacy["state_version"] and legacy["rooms_hash"]

        cursor = legacy["events"][-1]["seq"]
        args = {"room_id": rid, "after_seq": cursor, "known_version": legacy["state_version"]}
        same = _call(srv, "concile_app_state", args)
        assert same["unchanged"] is True and same["events"] == []

        # A boot poll without room_id yields a version scoped to the resolved room, so the
        # follow-up poll naming that room short-circuits immediately.
        boot = _call(srv, "concile_app_state", {})
        assert boot["room"]["room_id"] == rid and boot["state_version"].startswith(f"{rid}|")
        follow = _call(srv, "concile_app_state", {"room_id": rid, "after_seq": boot["events"][-1]["seq"], "known_version": boot["state_version"]})
        assert follow["unchanged"] is True

        # Long-poll returns as soon as something changes.
        threading.Timer(0.2, lambda: log.append_event(rid, author_seat="user", kind="question", content="news")).start()
        t0 = time.monotonic()
        changed = _call(srv, "concile_app_state", {**args, "wait_ms": 5000, "known_rooms_hash": legacy["rooms_hash"]})
        assert time.monotonic() - t0 < 3.0
        assert changed.get("unchanged") is None
        assert [e["content"] for e in changed["events"]] == ["news"]

        # Long-poll times out cleanly with `unchanged` when idle.
        cur2 = changed["events"][-1]["seq"]
        t0 = time.monotonic()
        idle = _call(srv, "concile_app_state", {"room_id": rid, "after_seq": cur2, "known_version": changed["state_version"], "wait_ms": 300})
        assert idle["unchanged"] is True and time.monotonic() - t0 >= 0.25

        # Rooms list omitted when the client already has the same rooms hash.
        h = _call(srv, "concile_app_state", {"room_id": rid})["rooms_hash"]
        slim = _call(srv, "concile_app_state", {"room_id": rid, "known_rooms_hash": h})
        assert "rooms" not in slim and slim["room"]["room_id"] == rid

        # `compact` strips duplicated partials of finished runs only.
        run = log.create_run(room_id=rid, round_id="r9", mode="chat", prompt_preview="p", seat_configs=room["seat_configs"][:1])
        hd = room["seat_configs"][0]["handle"]
        log.coalescer.update_seat(run["run_id"], hd, {"status": "completed", "partial_text": "LONG FINAL TEXT"})
        log.finish_run(run["run_id"], status="completed")
        full = _call(srv, "concile_app_state", {"room_id": rid})
        compact = _call(srv, "concile_app_state", {"room_id": rid, "compact": True})
        pick = lambda snap: next(r for r in snap["runs"] if r["run_id"] == run["run_id"])
        assert pick(full)["seat_states"][hd]["partial_text"] == "LONG FINAL TEXT"
        assert pick(compact)["seat_states"][hd]["partial_text"] == ""
    finally:
        orch.close()
        log.close()


# --------------------------------------------------------------------------- catalog


def test_catalog_loads_providers_in_parallel_and_serves_stale_while_revalidating(tmp_path):
    log = EventLog(db_path=tmp_path / "concile.db")
    agy, codex, claude, hermes = _QuietAdapter(0.5), _QuietAdapter(0.5), _QuietAdapter(0.5), _QuietHermes(0.5)
    opencode, pi, acp = _QuietAdapter(0.5), _QuietAdapter(0.5), _QuietAdapter(0.5)
    orch = ConcileOrchestrator(
        event_log=log,
        agy=agy,
        codex=codex,
        claude=claude,
        hermes=hermes,
        opencode=opencode,
        pi=pi,
        acp=acp,
    )
    try:
        t0 = time.monotonic()
        cat = orch.get_catalog()
        elapsed = time.monotonic() - t0
        assert set(cat["providers"]) == {"antigravity", "codex", "claude", "hermes", "opencode", "pi", "acp", "hermes_acp"}
        assert cat["providers"]["hermes"]["profiles"] == ["default"]
        assert elapsed < 1.5, f"provider catalogs must load in parallel (took {elapsed:.2f}s)"

        t0 = time.monotonic()
        orch.get_catalog()
        assert time.monotonic() - t0 < 0.3  # cached

        # Expire the cache: answer immediately from stale data, refresh in the background.
        orch.catalog._catalog_ts -= 10_000
        t0 = time.monotonic()
        stale = orch.get_catalog()
        assert time.monotonic() - t0 < 0.3
        assert stale["refreshing"] is True
        deadline = time.monotonic() + 3.0
        while orch.catalog._catalog_refreshing and time.monotonic() < deadline:
            time.sleep(0.05)
        assert orch.catalog._catalog_refreshing is False
        assert agy.calls[-1] is True  # background refresh bypasses adapter caches
    finally:
        orch.close()
        log.close()


# --------------------------------------------------------------------------- stop / cancel


class _BlockingAgy(_QuietAdapter):
    """Turn blocks until cancelled; registers itself only after a delay (Stop race)."""

    def __init__(self, register_delay: float = 0.0):
        super().__init__()
        self.register_delay = register_delay
        self.registered = threading.Event()
        self.cancelled = threading.Event()
        self.active_key = ""
        self.cancel_calls = 0

    def run_turn(self, prompt, **kw):
        time.sleep(self.register_delay)
        self.active_key = kw.get("run_key", "")
        self.registered.set()
        if not self.cancelled.wait(10):
            return {"transport": "fake", "thread_id": "t", "model": "m", "response": "done"}
        from concile.redaction import TurnCancelledError

        raise TurnCancelledError("cancelled")

    def cancel(self, key):
        self.cancel_calls += 1
        if self.registered.is_set() and key == self.active_key:
            self.cancelled.set()
            return True
        return False


def _only_agy_room(log, tmp_path):
    room = log.ensure_room(title="Stop", workspace_path=str(tmp_path))
    seats = [dict(s, enabled=(s["handle"] == "antigravity"), access_mode="turbo") for s in room["seat_configs"]]
    return log.ensure_room(room_id=room["room_id"], seat_configs=seats)


def _wait_status(log, run_id, timeout=6.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        run = log.get_run(run_id)
        if run and run["status"] != "running":
            return run
        time.sleep(0.05)
    raise AssertionError("run did not finish")


def test_stop_pressed_before_provider_registers_still_cancels(tmp_path):
    log = EventLog(db_path=tmp_path / "concile.db")
    agy = _BlockingAgy(register_delay=0.6)
    orch = ConcileOrchestrator(event_log=log, agy=agy, codex=_QuietAdapter(), claude=_QuietAdapter(), hermes=_QuietHermes())
    try:
        room = _only_agy_room(log, tmp_path)
        res = orch.send_message(SendRequest(room_id=room["room_id"], prompt="@antigravity lange Aufgabe"))
        time.sleep(0.15)  # turn is in flight but the provider has not registered its process yet
        orch.stop_room_run(room["room_id"])
        run = _wait_status(log, res["run_id"])
        assert agy.cancelled.is_set(), "retry loop must cancel the late-registering turn"
        assert run["seat_states"]["antigravity"]["status"] == "cancelled"
        assert run["status"] == "cancelled"
    finally:
        orch.close()
        log.close()


def test_stop_from_peer_process_cancels_owner_run(tmp_path):
    db = tmp_path / "concile.db"
    owner_log = EventLog(db_path=db)
    agy = _BlockingAgy()
    owner = ConcileOrchestrator(event_log=owner_log, agy=agy, codex=_QuietAdapter(), claude=_QuietAdapter(), hermes=_QuietHermes())
    peer_log = EventLog(db_path=db)
    peer = ConcileOrchestrator(event_log=peer_log, agy=_QuietAdapter(), codex=_QuietAdapter(), claude=_QuietAdapter(), hermes=_QuietHermes())
    try:
        room = _only_agy_room(owner_log, tmp_path)
        res = owner.send_message(SendRequest(room_id=room["room_id"], prompt="@antigravity lange Aufgabe"))
        assert agy.registered.wait(3)
        t0 = time.monotonic()
        peer.stop_room_run(room["room_id"])  # e.g. Stop clicked in the Hermes browser tab
        assert agy.cancelled.wait(3), "owner process must honour the cross-process Stop flag"
        assert time.monotonic() - t0 < 2.5
        assert _wait_status(owner_log, res["run_id"])["status"] == "cancelled"
    finally:
        owner.close()
        peer.close()
        owner_log.close()
        peer_log.close()


@pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX-only")
def test_terminate_tree_kills_grandchildren():
    proc = subprocess.Popen(
        ["/bin/sh", "-c", "sleep 30 & echo $!; wait"],
        stdout=subprocess.PIPE,
        text=True,
        **popen_group_kwargs(),
    )
    grandchild = int(proc.stdout.readline().strip())
    assert terminate_tree(proc, grace=1.0, wait=True) is True
    assert proc.poll() is not None
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        raise AssertionError("grandchild survived terminate_tree (would leak / hold pipes open)")


def test_codex_never_reruns_a_started_turn_via_exec_fallback(monkeypatch):
    from concile.codex_adapter import CodexAdapter

    adapter = CodexAdapter(codex_bin="/bin/true")

    def _started_then_failed(*_a, **kw):
        kw["on_turn_started"]("thr_1", "turn_1")
        raise RuntimeError("Codex turn failed: model overloaded")

    monkeypatch.setattr(adapter._client, "run_turn", _started_then_failed)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("exec fallback must not re-run a started turn"))
    with pytest.raises(RuntimeError, match="overloaded"):
        adapter.run_turn("hi", access_mode="full-access", room_id="room_x", run_key="room_x:codex")


# --------------------------------------------------------------------------- HTTP transport


def test_http_keepalive_etag_and_security_guards(tmp_path, monkeypatch):
    html = tmp_path / "concile.html"
    html.write_text("<!doctype html><html><body>v1</body></html>", encoding="utf-8")
    monkeypatch.setenv("CONCILE_APP_HTML", str(html))
    log = EventLog(db_path=tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log, agy=_QuietAdapter(), codex=_QuietAdapter(), claude=_QuietAdapter(), hermes=_QuietHermes())
    srv = concile_server.ConcileServer(orch)
    port = _free_port()
    httpd = concile_server.make_http_server(srv, host="127.0.0.1", port=port)
    t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    t.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/")
        r1 = conn.getresponse()
        body = r1.read().decode()
        etag = r1.getheader("ETag")
        assert r1.status == 200 and "v1" in body and etag
        assert "default-src 'none'" in (r1.getheader("Content-Security-Policy") or "")
        sock_before = conn.sock

        conn.request("GET", "/", headers={"If-None-Match": etag})
        r2 = conn.getresponse()
        r2.read()
        assert r2.status == 304
        assert conn.sock is sock_before, "HTTP/1.1 keep-alive must reuse the TCP connection"

        payload = json.dumps({"name": "concile_app_state", "arguments": {}})
        # Unauthenticated tool call MUST return 401 (D6)
        conn.request("POST", "/api/tool", body=payload, headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"})
        r_unauth = conn.getresponse()
        r_unauth.read()
        assert r_unauth.status == 401

        # Bootstrap worker-bound session via one-time capability exchange
        cap = srv.session_manager.mint_capability()["capability"]
        conn.request(
            "POST",
            "/api/session/exchange",
            body=json.dumps({"capability": cap}),
            headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"},
        )
        r_ex = conn.getresponse()
        proof = json.loads(r_ex.read())["session_proof"]
        assert r_ex.status == 200
        cookie_hdr = (r_ex.getheader("Set-Cookie") or "").split(";", 1)[0]

        conn.request(
            "POST",
            "/api/tool",
            body=payload,
            headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}", "Cookie": cookie_hdr, "X-Concile-Proof": proof},
        )
        r3 = conn.getresponse()
        data = json.loads(r3.read())
        assert r3.status == 200 and data["structuredContent"]["room"]["room_id"]
        assert conn.sock is sock_before

        # Rebuilt bundle (new size/mtime) is picked up without restart.
        time.sleep(0.01)
        html.write_text("<!doctype html><html><body>v2 rebuilt</body></html>", encoding="utf-8")
        assert "v2 rebuilt" in concile_server.load_app_html()
        conn.close()

        def _raw(method, path, headers, body=None):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request(method, path, body=body, headers=headers)
            resp = c.getresponse()
            resp.read()
            c.close()
            return resp.status

        assert _raw("POST", "/api/tool", {"Content-Type": "application/json", "Cookie": cookie_hdr, "X-Concile-Proof": proof}, payload) == 403
        assert _raw("POST", "/api/tool", {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}", "Cookie": cookie_hdr}, payload) == 401
        assert _raw("GET", "/health", {"Host": "evil.example:8787"}) == 403  # DNS rebinding
        assert _raw("POST", "/api/tool", {"Content-Type": "text/plain", "Origin": f"http://127.0.0.1:{port}", "Cookie": cookie_hdr, "X-Concile-Proof": proof}, payload) == 415
        assert _raw("POST", "/api/tool", {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}", "Cookie": cookie_hdr, "X-Concile-Proof": proof}, "[1,2]") == 400
        assert _raw("POST", "/api/tool", {"Content-Type": "application/json", "Origin": "null", "Cookie": cookie_hdr, "X-Concile-Proof": proof}, payload) == 403
    finally:
        httpd.shutdown()
        httpd.server_close()
        orch.close()
        log.close()


# --------------------------------------------------------------------------- Hermes plugin


def _load_hermes_plugin(monkeypatch, port: int):
    monkeypatch.setenv("CONCILE_HTTP_PORT", str(port))
    spec = importlib.util.spec_from_file_location(f"concile_hermes_plugin_{port}", ROOT / "plugins" / "hermes" / "__init__.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def test_hermes_plugin_detects_foreign_port_and_ignores_proxies(monkeypatch, tmp_path):
    import http.server

    class _Foreign(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            return

        def do_GET(self):
            data = b'{"ok":true,"server":"concile","version":"impostor"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    port = _free_port()
    foreign = http.server.HTTPServer(("127.0.0.1", port), _Foreign)
    threading.Thread(target=foreign.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")  # would break naive urllib health checks
        monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path))
        plugin = _load_hermes_plugin(monkeypatch, port)
        assert plugin.CONCILE_PORT == port
        assert "impostor" not in plugin._handle_concile_command("status")
        assert not (tmp_path / "run" / "worker.log").exists()
        t0 = time.monotonic()
        ok, msg = plugin._ensure_http_server()
        assert ok is False and any(tok in msg for tok in ("already used", "belegt", "已被其他服務佔用"))
        assert time.monotonic() - t0 < 5.0
    finally:
        foreign.shutdown()
        foreign.server_close()

    bad = _load_hermes_plugin(monkeypatch, 0)
    assert bad.CONCILE_PORT == 8787  # invalid port falls back to the default


# --------------------------------------------------------------------------- Markdown XSS (Node)


_NODE = shutil.which("node")
_ESBUILD = ROOT / "ui" / "node_modules" / ".bin" / "esbuild"


@pytest.mark.skipif(not (_NODE and _ESBUILD.exists()), reason="node/esbuild not available")
def test_markdown_renderer_blocks_attribute_breakout_and_remote_images(tmp_path):
    bundle = tmp_path / "md.cjs"
    subprocess.run(
        [str(_ESBUILD), str(ROOT / "ui" / "src" / "markdown.ts"), "--bundle", "--platform=node", "--format=cjs", f"--outfile={bundle}"],
        check=True,
        capture_output=True,
        cwd=str(ROOT / "ui"),
    )
    script = tmp_path / "check.cjs"
    script.write_text(
        f"""
const md = require({json.dumps(str(bundle))});
const cases = {{
  mathInLink: md.renderMarkdownHtml('[click](http://x.example/$\\\\alpha$) and $\\\\beta$'),
  image: md.renderMarkdownHtml('![pixel](https://evil.example/leak?d=secret)'),
  rawHtml: md.renderMarkdownHtml('<img src=x onerror=alert(1)><script>alert(2)</script>'),
  jsLink: md.renderMarkdownHtml('[x](javascript:alert(1))'),
  forgedSlot: md.renderMarkdownHtml('CONCILEMATHSLOT0END $x^2$'),
}};
process.stdout.write(JSON.stringify(cases));
""",
        encoding="utf-8",
    )
    out = json.loads(subprocess.run([_NODE, str(script)], check=True, capture_output=True, text=True).stdout)
    href = out["mathInLink"].split('href="', 1)[1].split('"', 1)[0]
    assert "<" not in href and "math" not in href.lower()
    assert "<math" in out["mathInLink"]  # inline math in text still renders
    assert "<img" not in out["image"] and "md-image-chip" in out["image"]
    assert "<img" not in out["rawHtml"] and "<script" not in out["rawHtml"]
    assert "javascript:" not in out["jsLink"]
    assert "CONCILEMATHSLOT0END" in out["forgedSlot"]  # literal text stays literal


# --------------------------------------------------------------------------- RCA Perf Regressions


def test_idle_scheduler_does_not_bump_change_token_or_wake_long_poll(tmp_path):
    from concile.scheduler import ConcileScheduler

    log = EventLog(db_path=tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log, agy=_QuietAdapter(), codex=_QuietAdapter())
    srv = concile_server.ConcileServer(orch)
    engine = ConcileScheduler(log, lambda _s: None)
    try:
        room = log.ensure_room(title="IdlePoll")
        rid = room["room_id"]
        init = _call(srv, "concile_app_state", {"room_id": rid, "compact": True})
        tok_before = log.change_token()

        # Polling empty due schedules must NOT open a write txn or bump change_token.
        for _ in range(5):
            assert engine.claim_due_schedules() == []
        assert log.change_token() == tok_before

        # Long-poll must stay asleep while idle scheduler ticks every 40ms.
        stop_ticks = threading.Event()

        def _tick_loop():
            while not stop_ticks.is_set():
                engine.claim_due_schedules()
                time.sleep(0.04)

        ticker = threading.Thread(target=_tick_loop, daemon=True)
        ticker.start()
        t0 = time.monotonic()
        try:
            idle = _call(
                srv,
                "concile_app_state",
                {"room_id": rid, "after_seq": 0, "known_version": init["state_version"], "wait_ms": 280, "compact": True},
            )
        finally:
            stop_ticks.set()
            ticker.join(timeout=1.0)
        elapsed = time.monotonic() - t0
        assert idle.get("unchanged") is True
        assert elapsed >= 0.22
    finally:
        orch.close()
        log.close()


def test_long_poll_waking_on_mutation_never_serves_stale_cache_and_compact_preserves_active_runs(tmp_path):
    log = EventLog(db_path=tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log, agy=_QuietAdapter(), codex=_QuietAdapter())
    srv = concile_server.ConcileServer(orch)
    try:
        room = log.ensure_room(title="WakeFresh")
        rid = room["room_id"]
        e1 = log.append_event(rid, author_seat="user", kind="question", content="seed")

        # Populate state cache for (rid, 160, e1.seq, compact=True) at token T1.
        s1 = _call(srv, "concile_app_state", {"room_id": rid, "after_seq": e1["seq"], "compact": True})
        v1 = s1["state_version"]
        assert s1["events"] == []

        # Trigger a real mutation 100ms into long-poll; must return NEW state_version and new event.
        threading.Timer(
            0.1,
            lambda: log.append_event(rid, author_seat="codex", kind="proposal", content="fresh reply"),
        ).start()
        s2 = _call(
            srv,
            "concile_app_state",
            {"room_id": rid, "after_seq": e1["seq"], "known_version": v1, "wait_ms": 3000, "compact": True},
        )
        assert s2.get("unchanged") is None
        assert s2["state_version"] != v1
        assert [ev["content"] for ev in s2["events"]] == ["fresh reply"]

        # Compact mode strips duplicated partials from historical `runs` even while running,
        # while keeping full live `partial_text`/`partial_thinking` intact in `active_runs`/`active_run`.
        run = log.create_run(room_id=rid, round_id="r_live", mode="chat", prompt_preview="p", seat_configs=room["seat_configs"][:1])
        hd = room["seat_configs"][0]["handle"]
        log.coalescer.update_seat(run["run_id"], hd, {"status": "streaming", "partial_text": "LIVE STREAM", "partial_thinking": "LIVE THINK"})
        compact_live = _call(srv, "concile_app_state", {"room_id": rid, "compact": True})
        hist_run = next(r for r in compact_live["runs"] if r["run_id"] == run["run_id"])
        act_run = next(r for r in compact_live["active_runs"] if r["run_id"] == run["run_id"])
        assert hist_run["seat_states"][hd]["partial_text"] == ""
        assert hist_run["seat_states"][hd]["partial_thinking"] == ""
        assert act_run["seat_states"][hd]["partial_text"] == "LIVE STREAM"
        assert act_run["seat_states"][hd]["partial_thinking"] == "LIVE THINK"
        assert compact_live["active_run"]["seat_states"][hd]["partial_text"] == "LIVE STREAM"
    finally:
        orch.close()
        log.close()


def test_redaction_prefilter_preserves_all_secret_patterns_and_is_fast():
    # Construct synthetic secret-shaped fixtures dynamically (no literal credential strings).
    cases = [
        ("Bearer " + "AbCdEf1234567890" * 2, "AbCdEf1234567890"),
        ("s" + "k-" + "abcDEF123456789012345678", "abcDEF123456789012345678"),
        ("g" + "hp_" + "AbCdEf12345678901234567890", "AbCdEf12345678901234567890"),
        ("AK" + "IA" + "0123456789ABCDEF", "0123456789ABCDEF"),
        ("AI" + "za" + "SyAbCdEfGhIjKlMnOpQrStUvWxYz0123456789", "SyAbCdEfGhIjKlMnOpQrStUvWxYz0123456789"),
        ("xo" + "xb-" + "1234567890-abcdefghij", "1234567890-abcdefghij"),
        ("ey" + "JhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0." + "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c", "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"),
        ("https://alice:" + "mySecretPass99" + "@example.com/repo", "mySecretPass99"),
        ("http://127.0.0.1:8787/#ca" + "p=" + "tok_ABCDEF1234567890", "tok_ABCDEF1234567890"),
        ("concile_session" + "=" + "sess_ABCDEF1234567890", "sess_ABCDEF1234567890"),
        ("api_" + "key=" + "supersecretvalue1234", "supersecretvalue1234"),
        ("session_" + "proof=" + "proofvalue12345678", "proofvalue12345678"),
        ("-----BEGIN " + "PRIVATE KEY-----\nabcdef123456\n-----END " + "PRIVATE KEY-----", "abcdef123456"),
    ]
    for sample, leaked in cases:
        out = redact_text(sample)
        assert leaked not in out, f"Failed to redact sample: {sample!r} -> {out!r}"

    # Fast-reject throughput on 2,000 benign short strings (<256 chars, uncached).
    benign = [f"seat-status-{i}: completed round {i % 17} cleanly" for i in range(2000)]
    t0 = time.perf_counter()
    for s in benign:
        assert redact_text(s) == s
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 80.0, f"Redaction prefilter too slow: {elapsed_ms:.1f}ms for 2000 strings"


def test_catalog_discovery_cache_avoids_repeated_agy_subprocess_calls(tmp_path):
    class _CountingAgy(_QuietAdapter):
        def __init__(self):
            super().__init__(0.0)
            self.agent_calls = 0

        def list_agents(self, force_refresh: bool = False):
            self.agent_calls += 1
            return [{"id": "default", "label": "Default"}]

    class _CountingCodex(_QuietAdapter):
        def __init__(self):
            super().__init__(0.0)
            self.skill_calls = 0

        def list_skills(self, workspace: str = "", force_refresh: bool = False):
            self.skill_calls += 1
            return []

        def supports_structured_interview(self) -> bool:
            return True

    log = EventLog(db_path=tmp_path / "concile.db")
    agy = _CountingAgy()
    codex = _CountingCodex()
    orch = ConcileOrchestrator(event_log=log, agy=agy, codex=codex)
    try:
        room = log.ensure_room(title="CatalogCache", workspace_path=str(tmp_path))
        rid = room["room_id"]
        orch.get_catalog(room_id=rid, force_refresh=False)
        orch.get_catalog(room_id=rid, force_refresh=False)
        orch.get_catalog(room_id=rid, force_refresh=False)
        assert agy.agent_calls == 1
        assert codex.skill_calls == 1

        # force_refresh=True invalidates discovery cache and re-queries adapters.
        orch.get_catalog(room_id=rid, force_refresh=True)
        assert agy.agent_calls == 2
        assert codex.skill_calls == 2
    finally:
        orch.close()
        log.close()


def test_orchestrator_coord_pool_stale_lease_import_and_batch_fences(tmp_path):
    import concile.orchestrator as orch_mod
    from concile.execution_ledger import ExecutionLedger, StaleLeaseOwnerError

    assert hasattr(orch_mod, "StaleLeaseOwnerError")
    assert orch_mod.StaleLeaseOwnerError is StaleLeaseOwnerError

    log = EventLog(db_path=tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log, agy=_QuietAdapter(), codex=_QuietAdapter())
    try:
        assert orch.executors.coord is not orch.executors.seat
        lock = orch.seat_locks.get("room_evict", "codex")
        assert "room_evict:codex" in orch.seat_locks.locks
        orch.seat_locks.evict_room("room_evict")
        assert "room_evict:codex" not in orch.seat_locks.locks
        assert lock is not None

        ledger = ExecutionLedger(log)
        room = log.ensure_room(title="FenceBatch")
        rid = room["room_id"]
        lease = ledger.acquire_seat_lease(
            room_id=rid,
            seat_handle="codex",
            owner_id="run_1",
            owner_pid=os.getpid(),
            ttl_seconds=60,
        )
        # Valid batch passes cleanly.
        ledger.assert_fences([(lease["lease_key"], "run_1", int(lease["generation"]))])
        # Wrong generation raises StaleLeaseOwnerError.
        with pytest.raises(StaleLeaseOwnerError):
            ledger.assert_fences([(lease["lease_key"], "run_1", int(lease["generation"]) + 99)])
    finally:
        orch.close()
        log.close()


def test_workspace_anchor_fast_ignored_detection_and_non_git_prior_reuse(tmp_path, monkeypatch):
    import concile.workspace_evidence as we

    # 1. Git repo with ignored directory sets truncated=True quickly without hanging on -uall.
    repo = tmp_path / "git_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
    (repo / ".gitignore").write_text("cache/\n", encoding="utf-8")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore", "app.py"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)
    (repo / "cache" / "deep").mkdir(parents=True)
    (repo / "cache" / "deep" / "blob.bin").write_bytes(b"secret" * 100)

    t0 = time.monotonic()
    anchor = we.capture_workspace_anchor(str(repo))
    assert time.monotonic() - t0 < 2.0
    assert anchor["kind"] == "git"
    assert anchor["truncated"] is True

    # 2. Non-git workspace reuses cached file hashes from prior_anchor when (size, mtime_ns) match.
    plain = tmp_path / "plain_ws"
    plain.mkdir()
    (plain / "a.txt").write_text("hello world\n", encoding="utf-8")
    a1 = we.capture_workspace_anchor(str(plain))
    assert a1["kind"] == "non_git"
    assert "a.txt" in (a1.get("file_meta") or {})

    monkeypatch.setattr(we, "_sha256_file", lambda _p: (_ for _ in ()).throw(AssertionError("should reuse prior hash")))
    a2 = we.capture_workspace_anchor(str(plain), prior_anchor=a1)
    assert a2["file_hashes"]["a.txt"] == a1["file_hashes"]["a.txt"]


@pytest.mark.skipif(not (_NODE and _ESBUILD.exists()), reason="node/esbuild not available")
def test_markdown_renderer_perf_cache_display_math_and_code_fence_logs(tmp_path):
    bundle = tmp_path / "md_perf.cjs"
    subprocess.run(
        [str(_ESBUILD), str(ROOT / "ui" / "src" / "markdown.ts"), "--bundle", "--platform=node", "--format=cjs", f"--outfile={bundle}"],
        check=True,
        capture_output=True,
        cwd=str(ROOT / "ui"),
    )
    script = tmp_path / "check_perf.cjs"
    script.write_text(
        f"""
const md = require({json.dumps(str(bundle))});
// 1. Multi-line display math with blank line inside must NOT split mid-block.
const mathSplit = md.splitStableMarkdownPrefix("Intro\\n\\n$$\\na = 1\\n\\nb = 2\\n$$");
// 2. Activity log lines inside fenced code block must NOT be collapsed.
const fencedLogs = "```text\\n" + Array.from({{length: 7}}, (_, i) => `Analyzed file_${{i}}.py`).join("\\n") + "\\n```";
const fencedHtml = md.renderMarkdownHtml(fencedLogs, false);
// 3. Adversarial table-like whitespace must finish linearly (no O(n^2) regex stall).
const t0 = performance.now();
const adv = "| col |" + " ".repeat(20000) + "\\nplain line";
md.renderMarkdownHtml(adv, false);
const advMs = performance.now() - t0;
// 4. LRU cache hit returns identical HTML instantaneously on second static render.
const doc = "# Title\\n\\n| A | B |\\n|---|---|\\n| 1 | 2 |\\n\\nParagraph with **bold**.";
const h1 = md.renderMarkdownHtml(doc, false);
const t1 = performance.now();
const h2 = md.renderMarkdownHtml(doc, false);
const cacheMs = performance.now() - t1;
process.stdout.write(JSON.stringify({{ mathSplit, fencedHtml, advMs, same: h1 === h2, cacheMs }}));
""",
        encoding="utf-8",
    )
    out = json.loads(subprocess.run([_NODE, str(script)], check=True, capture_output=True, text=True).stdout)
    assert out["mathSplit"]["frozen"] == "Intro\n"
    assert "$$" in out["mathSplit"]["tail"]
    assert "md-log-collapse" not in out["fencedHtml"]
    assert out["advMs"] < 500.0
    assert out["same"] is True
    assert out["cacheMs"] < 5.0


# --------------------------------------------------------------------------- Stage 1 Round-2 Perf Regressions


def test_stage1_sqlite_query_plans_have_zero_temp_btrees_and_use_dedup_index(tmp_path):
    from concile.execution_ledger import ExecutionLedger
    from concile.workflow.engine import WorkflowEngine

    log = EventLog(db_path=tmp_path / "concile.db")
    WorkflowEngine(log, ExecutionLedger(log))
    try:
        room = log.ensure_room(title="PlanCheck")
        rid = room["room_id"]
        with log._read() as conn:
            def _plan(sql: str, params: tuple = ()) -> str:
                rows = conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
                return " | ".join(str(r[-1]) for r in rows)

            p_wf = _plan("SELECT * FROM workflows WHERE room_id = ? ORDER BY updated_at DESC, workflow_id LIMIT 20", (rid,))
            assert "TEMP B-TREE" not in p_wf, f"workflows query still uses temp B-tree: {p_wf}"

            p_sched = _plan("SELECT * FROM schedules WHERE room_id = ? ORDER BY created_at ASC, schedule_id LIMIT 200", (rid,))
            assert "TEMP B-TREE" not in p_sched, f"schedules query still uses temp B-tree: {p_sched}"

            p_dedup = _plan("UPDATE request_dedup SET status = 'completed' WHERE run_id = ?", ("run_123",))
            assert "idx_request_dedup_run_all" in p_dedup, f"request_dedup missed run_id index: {p_dedup}"

            p_runs = _plan("SELECT run_id FROM runs WHERE room_id = ? ORDER BY created_at DESC, run_id LIMIT 10", (rid,))
            assert "TEMP B-TREE" not in p_runs, f"runs query still uses temp B-tree: {p_runs}"

            p_goals = _plan("SELECT goal_id FROM goals WHERE room_id = ? ORDER BY updated_at DESC, goal_id LIMIT 20", (rid,))
            assert "TEMP B-TREE" not in p_goals, f"goals query still uses temp B-tree: {p_goals}"
    finally:
        log.close()


def test_stage1_state_runs_hash_elision_compact_metadata_and_compact_catalog(tmp_path):
    log = EventLog(db_path=tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log, agy=_QuietAdapter(), codex=_QuietAdapter())
    srv = concile_server.ConcileServer(orch)
    try:
        room = log.ensure_room(title="SlimWire", workspace_path=str(tmp_path))
        rid = room["room_id"]
        log.append_event(
            rid,
            author_seat="codex",
            kind="proposal",
            content="Applied patch cleanly.",
            metadata={"diff": "diff --git a/x.py b/x.py\n+ok\n" * 50, "diff_summary": "1 file changed", "file_refs": ["x.py"]},
        )
        run = log.create_run(room_id=rid, round_id="r1", mode="chat", prompt_preview="p", seat_configs=room["seat_configs"][:1])
        log.finish_run(run["run_id"], status="completed")

        c1 = _call(srv, "concile_app_state", {"room_id": rid, "compact": True})
        assert "runs_hash" in c1 and c1["runs_hash"]
        assert "schedules" not in c1
        ev_meta = c1["events"][-1]["metadata"]
        assert ev_meta.get("has_diff") is True
        assert ev_meta.get("diff_summary") == "1 file changed"
        assert "diff" not in ev_meta
        assert "file_refs" not in ev_meta

        # Echoing known_runs_hash omits `runs` completely on incremental poll.
        c2 = _call(
            srv,
            "concile_app_state",
            {
                "room_id": rid,
                "after_seq": c1["events"][-1]["seq"],
                "known_rooms_hash": c1["rooms_hash"],
                "known_runs_hash": c1["runs_hash"],
                "compact": True,
            },
        )
        assert "rooms" not in c2
        assert "runs" not in c2

        # Compact catalog hoists min_versions once and drops UI-unused per-command fields.
        full_cat = _call(srv, "concile_app_catalog", {"room_id": rid})
        slim_cat = _call(srv, "concile_app_catalog", {"room_id": rid, "compact": True})
        assert len(slim_cat["slashCommands"]) == len(full_cat["slashCommands"])
        assert "min_versions" in slim_cat
        for cmd in slim_cat["slashCommands"]:
            assert "provider_modes" not in cmd
            assert "min_versions" not in cmd
        assert len(json.dumps(slim_cat)) < len(json.dumps(full_cat)) * 0.75
        assert len(json.dumps(slim_cat["slashCommands"])) < len(json.dumps(full_cat["slashCommands"])) * 0.70
    finally:
        orch.close()
        log.close()


def test_stage1_catalog_discovery_single_flight_and_no_error_caching():
    from concile.catalog_service import CatalogDiscoveryCache

    cache = CatalogDiscoveryCache(ttl_seconds=60.0)
    calls = {"n": 0}
    barrier = threading.Barrier(3)

    def _slow_loader():
        calls["n"] += 1
        time.sleep(0.08)
        return ["a", "b"]

    results = []
    def _worker():
        barrier.wait()
        results.append(cache.get_or_load(("k",), _slow_loader))

    threads = [threading.Thread(target=_worker) for _ in range(3)]
    for t_th in threads:
        t_th.start()
    for t_th in threads:
        t_th.join()
    assert calls["n"] == 1
    assert all(r == ["a", "b"] for r in results)
    # Returned list is a shallow copy — mutating it must not corrupt cached entry.
    results[0].append("mutated")
    assert cache.get_or_load(("k",), _slow_loader) == ["a", "b"]

    # Transient errors return fallback without caching the failure for 60s.
    fail_once = {"failed": False}
    def _flaky():
        if not fail_once["failed"]:
            fail_once["failed"] = True
            raise RuntimeError("transient subprocess error")
        return ["recovered"]

    assert cache.get_or_load(("flaky",), _flaky, fallback=[], has_fallback=True) == []
    assert cache.get_or_load(("flaky",), _flaky, fallback=[], has_fallback=True) == ["recovered"]


def test_stage1_batched_heartbeat_no_notify_and_fast_worktree_lightweight(tmp_path):
    from concile.execution_ledger import ExecutionLedger
    from concile.worktree_manager import WorktreeManager

    log = EventLog(db_path=tmp_path / "concile.db")
    ledger = ExecutionLedger(log)
    try:
        room = log.ensure_room(title="HBTest")
        rid = room["room_id"]
        lease = ledger.acquire_seat_lease(room_id=rid, seat_handle="codex", owner_id="run_hb", owner_pid=os.getpid(), ttl_seconds=30)
        lv_before = log._local_version
        ledger.heartbeat_leases([(lease["lease_key"], "run_hb", int(lease["generation"]))], ttl_seconds=60.0)
        assert log._local_version == lv_before
    finally:
        log.close()

    repo = tmp_path / "wt_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
    (repo / "f.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "f.py"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)

    wm = WorktreeManager(tmp_path / "data")
    assert wm.has_commits(repo) is True
    assert wm.has_commits(tmp_path / "nonexistent") is False
    wm.provision_worktree("room_wt1", "codex", repo)
    wts = wm.list_worktrees("room_wt1", lightweight=True)
    assert len(wts) == 1 and wts[0]["clean"] is True and wts[0]["diff_text"] == ""


def test_gate1_worktree_symlink_dir_rejected_and_git_anchor_ignored_subdir_marks_truncated(tmp_path):
    from concile.workspace_evidence import capture_workspace_anchor
    from concile.worktree_manager import WorktreeManager, WorktreeSecurityError

    repo = tmp_path / "sec_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
    (repo / "base.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "base.py"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)

    # 1. Non-gitignored `new_pkg/build/out.py` inside untracked folder MUST set truncated=True fail-closed.
    (repo / "new_pkg" / "build").mkdir(parents=True)
    (repo / "new_pkg" / "build" / "out.py").write_text("y = 2\n", encoding="utf-8")
    anchor = capture_workspace_anchor(str(repo))
    assert anchor["truncated"] is True

    # 2. Symlinked directory inside an untracked folder in a worktree MUST raise WorktreeSecurityError.
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    (outside / "secret.txt").write_text("nope\n", encoding="utf-8")
    wm = WorktreeManager(tmp_path / "wt_data")
    info = wm.provision_worktree("room_sym", "codex", repo)
    wt = Path(info["worktree_path"])
    (wt / "untracked_pkg").mkdir()
    (wt / "untracked_pkg" / "link_dir").symlink_to(outside)
    with pytest.raises(WorktreeSecurityError):
        wm.inspect_worktree("room_sym", "codex")


@pytest.mark.skipif(not (_NODE and _ESBUILD.exists()), reason="node/esbuild not available")
def test_stage2_mcp_app_bridge_protocol_parity():
    ui_dir = Path(__file__).resolve().parents[1] / "ui"
    node_script = r"""
import esbuild from 'esbuild';
import assert from 'node:assert/strict';

const built = await esbuild.build({
  entryPoints: ['src/mcp_app_bridge.ts'],
  bundle: true,
  format: 'esm',
  platform: 'node',
  write: false,
});
const modUrl = 'data:text/javascript;base64,' + Buffer.from(built.outputFiles[0].text).toString('base64');
const { App, PostMessageTransport, LATEST_PROTOCOL_VERSION, applyDocumentTheme, applyHostStyleVariables, chooseTheme } = await import(modUrl);

assert.equal(LATEST_PROTOCOL_VERSION, '2026-01-26');

// Mock in-memory bidirectional SEP-1865 host transport
const sent = [];
let appOnMsg = null;
const hostTransport = {
  set onmessage(fn) { appOnMsg = fn; },
  get onmessage() { return appOnMsg; },
  async start() {},
  async close() { appOnMsg = null; },
  async send(msg) {
    sent.push(msg);
    if (msg.method === 'ui/initialize') {
      queueMicrotask(() => appOnMsg?.({
        jsonrpc: '2.0',
        id: msg.id,
        result: {
          protocolVersion: '2026-01-26',
          hostInfo: { name: 'Antigravity', version: '2.0' },
          hostCapabilities: { openLinks: {}, serverTools: {} },
          hostContext: { theme: 'dark', locale: 'de' },
        },
      }));
    } else if (msg.method === 'tools/call') {
      if (msg.params?.name === 'slow_with_progress') {
        const token = msg.params?._meta?.progressToken;
        setTimeout(() => appOnMsg?.({ jsonrpc: '2.0', method: 'notifications/progress', params: { progressToken: token, progress: 1 } }), 35);
        setTimeout(() => appOnMsg?.({ jsonrpc: '2.0', id: msg.id, result: { structuredContent: { ok: true, token } } }), 70);
      } else if (msg.params?.name === 'fail_rpc') {
        queueMicrotask(() => appOnMsg?.({ jsonrpc: '2.0', id: msg.id, error: { code: -32050, message: 'boom', data: { detail: 1 } } }));
      } else if (msg.params?.name === 'never_replies') {
        // intentionally silent to verify timeout + notifications/cancelled
      } else {
        queueMicrotask(() => appOnMsg?.({ jsonrpc: '2.0', id: msg.id, result: { structuredContent: { echo: msg.params } } }));
      }
    } else if (msg.method === 'ui/open-link') {
      queueMicrotask(() => appOnMsg?.({ jsonrpc: '2.0', id: msg.id, result: { isError: false } }));
    }
  },
};

const app = new App({ name: 'Concile', version: '1.0.0' }, {}, { autoResize: false });
const events = [];
app.ontoolinput = (p) => events.push(['input', p]);
app.ontoolresult = (p) => events.push(['result', p]);
app.onhostcontextchanged = (p) => events.push(['ctx', p, app.getHostContext()]);

await app.connect(hostTransport);
assert.equal(sent[0].method, 'ui/initialize');
assert.equal(sent[0].id, 0);
assert.equal(sent[0].params.protocolVersion, '2026-01-26');
assert.deepEqual(sent[1], { jsonrpc: '2.0', method: 'ui/notifications/initialized' });
assert.deepEqual(app.getHostVersion(), { name: 'Antigravity', version: '2.0' });
assert.deepEqual(app.getHostContext(), { theme: 'dark', locale: 'de' });

// Host ping & unknown request handling
hostTransport.onmessage({ jsonrpc: '2.0', id: 42, method: 'ping', params: {} });
hostTransport.onmessage({ jsonrpc: '2.0', id: 43, method: 'unknown/method', params: {} });
await new Promise((r) => setTimeout(r, 10));
assert.deepEqual(sent.find((m) => m.id === 42), { jsonrpc: '2.0', id: 42, result: {} });
assert.equal(sent.find((m) => m.id === 43).error.code, -32601);

// Host notifications & shallow hostContext merge BEFORE callback
hostTransport.onmessage({ jsonrpc: '2.0', method: 'ui/notifications/tool-input', params: { arguments: { a: 1 } } });
hostTransport.onmessage({ jsonrpc: '2.0', method: 'ui/notifications/tool-result', params: { structuredContent: { room: {} } } });
hostTransport.onmessage({ jsonrpc: '2.0', method: 'ui/notifications/host-context-changed', params: { theme: 'light' } });
assert.equal(events[0][0], 'input');
assert.equal(events[1][0], 'result');
assert.deepEqual(events[2][2], { theme: 'light', locale: 'de' });

// callServerTool with progress timeout reset (timeout=55ms, progress at 35ms, reply at 70ms -> must succeed!)
const progRes = await app.callServerTool({ name: 'slow_with_progress', arguments: {} }, { timeout: 55 });
assert.equal(progRes.structuredContent.ok, true);

// openLink
const linkRes = await app.openLink({ url: 'https://example.com' });
assert.equal(linkRes.isError, false);

// JSON-RPC error propagation
await assert.rejects(
  () => app.callServerTool({ name: 'fail_rpc', arguments: {} }),
  (err) => err.code === -32050 && err.data?.detail === 1,
);

// Request timeout sends notifications/cancelled
await assert.rejects(
  () => app.callServerTool({ name: 'never_replies', arguments: {} }, { timeout: 30 }),
  (err) => err.code === -32001,
);
assert.ok(sent.some((m) => m.method === 'notifications/cancelled'));

// PostMessageTransport source and jsonrpc filtering
const listeners = new Map();
const fakeParent = { posted: [], postMessage(m, origin) { this.posted.push([m, origin]); } };
globalThis.window = {
  parent: fakeParent,
  addEventListener(type, fn) { listeners.set(type, fn); },
  removeEventListener(type, fn) { if (listeners.get(type) === fn) listeners.delete(type); },
};
const pm = new PostMessageTransport(fakeParent, fakeParent);
const received = [];
pm.onmessage = (m) => received.push(m);
await pm.start();
listeners.get('message')({ source: {}, data: { jsonrpc: '2.0', method: 'ping' } });
listeners.get('message')({ source: fakeParent, data: { method: 'not-jsonrpc' } });
listeners.get('message')({ source: fakeParent, data: { jsonrpc: '2.0', method: 'ui/notifications/tool-input', params: {} } });
assert.equal(received.length, 1);
await pm.close();
assert.equal(listeners.size, 0);

// Theme & style helpers
const attrs = {};
const props = {};
globalThis.document = {
  documentElement: {
    setAttribute(k, v) { attrs[k] = v; },
    style: { colorScheme: '', setProperty(k, v) { props[k] = v; } },
  },
};
applyDocumentTheme('dark');
assert.equal(attrs['data-theme'], 'dark');
assert.equal(globalThis.document.documentElement.style.colorScheme, 'dark');
applyHostStyleVariables({ '--color-text-primary': '#fff', '--unused': undefined });
assert.deepEqual(props, { '--color-text-primary': '#fff' });
// Manual choice survives host changes even when the sandbox denies persistent storage.
chooseTheme('light');
assert.equal(attrs['data-theme'], 'light');
assert.equal(props['--color-text-primary'], '');
applyDocumentTheme('dark');
applyHostStyleVariables({ '--color-text-primary': '#eee' });
assert.equal(attrs['data-theme'], 'light');
assert.equal(props['--color-text-primary'], '');
chooseTheme('system');
assert.equal(attrs['data-theme'], 'dark');
assert.equal(props['--color-text-primary'], '#eee');
applyDocumentTheme('light');
assert.equal(attrs['data-theme'], 'light');


await app.close();
console.log('OK');
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", node_script],
        cwd=str(ui_dir),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"mcp_app_bridge test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "OK" in proc.stdout


@pytest.mark.skipif(not (_NODE and _ESBUILD.exists()), reason="node/esbuild not available")
def test_bundle_component_budgets(tmp_path):
    """Per-component budgets in ui/budget.json (katex, marked, i18n, app, css) hold and are enforced by ui/build.mjs."""
    bad_budget = tmp_path / "budget.json"
    bad_budget.write_text(json.dumps({"maxBundleBytes": 1, "components": {"katex": 1}}), encoding="utf-8")
    node_script = r"""
import { BUNDLE_COMPONENTS, buildUi, bundleBudgetViolations, readBundleBudget } from './build.mjs';

const { sizes } = await buildUi({ write: false });
const budget = readBundleBudget();
const over = {};
for (const name of BUNDLE_COMPONENTS) {
  const grown = { totalBytes: sizes.totalBytes, components: { ...sizes.components, [name]: budget.components[name] + 1 } };
  over[name] = bundleBudgetViolations(grown, budget);
}
let badBudgetError = '';
try { readBundleBudget(process.argv[1]); } catch (err) { badBudgetError = String(err.message); }
console.log(JSON.stringify({ components: BUNDLE_COMPONENTS, sizes, budget, violations: bundleBudgetViolations(sizes, budget), over, badBudgetError }));
"""
    proc = subprocess.run(
        [_NODE, "--input-type=module", "-e", node_script, str(bad_budget)],
        cwd=str(ROOT / "ui"),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, f"bundle budget probe failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr[-2000:]}"
    report = json.loads(proc.stdout.strip().splitlines()[-1])
    sizes, budget = report["sizes"], report["budget"]
    assert report["violations"] == [], report["violations"]
    assert sorted(budget["components"]) == sorted(report["components"]) == sorted(sizes["components"])
    for name, limit in budget["components"].items():
        assert 0 < sizes["components"][name] <= limit, (name, sizes["components"][name], limit)
    assert sum(sizes["components"].values()) <= sizes["totalBytes"] < budget["maxBundleBytes"]
    # Enforcement: one byte over any component budget is a build-failing violation; a malformed budget is rejected.
    for name in report["components"]:
        assert any(f"components.{name}=" in v for v in report["over"][name]), (name, report["over"][name])
    assert "components must be exactly" in report["badBudgetError"], report["badBudgetError"]


def test_stage2_katex_mathml_only_parity_and_bundle_budget():
    ui_dir = Path(__file__).resolve().parents[1] / "ui"
    dist_html = ui_dir / "dist" / "concile.html"
    assert dist_html.is_file(), "ui/dist/concile.html must be built"
    html_bytes = dist_html.read_bytes()
    budget = json.loads((Path(__file__).resolve().parents[1] / "ui" / "budget.json").read_text())["maxBundleBytes"]
    assert len(html_bytes) < budget, f"Expected concile.html < {budget} B, got {len(html_bytes) / 1024:.1f} KiB"
    html_text = html_bytes.decode("utf-8")
    assert "@modelcontextprotocol/ext-apps" not in html_text
    assert not re.search(r"/Users/[^/]+/", html_text)
    if not (_NODE and _ESBUILD.exists()):
        return

    node_script = r"""
import esbuild from 'esbuild';
import assert from 'node:assert/strict';
import katexFull from 'katex';
import { createKatexMathmlOnlyPlugin } from './build.mjs';

const res = await esbuild.build({
  stdin: { contents: 'export { default } from "katex";', resolveDir: process.cwd(), loader: 'ts' },
  bundle: true,
  format: 'esm',
  plugins: [createKatexMathmlOnlyPlugin()],
  write: false,
});
const modUrl = 'data:text/javascript;base64,' + Buffer.from(res.outputFiles[0].text).toString('base64');
const katexSlim = (await import(modUrl)).default;

const formulas = [
  'x^2 + y^2 = z^2',
  '\\frac{-b \\pm \\sqrt{b^2 - 4ac}}{2a}',
  '\\sum_{i=1}^{n} i^2 = \\frac{n(n+1)(2n+1)}{6}',
  '\\int_{-\\infty}^{\\infty} e^{-x^2}\\,dx = \\sqrt{\\pi}',
  '\\binom{n}{k} = \\frac{n!}{k!(n-k)!}',
  '\\begin{pmatrix} a & b \\\\ c & d \\end{pmatrix}',
  'f(x) = \\begin{cases} x^2 & x \\ge 0 \\\\ -x & x < 0 \\end{cases}',
  '\\begin{aligned} a &= b + c \\\\ d &= e + f \\end{aligned}',
  '\\mathbb{R}, \\mathfrak{g}, \\mathscr{L}, \\mathcal{O}(n \\log n)',
  '\\text{Привет} + \\text{日本語} + \\textbf{bold} + \\texttt{code}',
  '\\LaTeX \\quad \\TeX',
  '\\widehat{xyz} + \\overbrace{a+b}^{n} + A \\xrightarrow[g]{f} B',
  '\\cancel{x} + \\boxed{E = mc^2} + \\left( \\frac{a}{b} \\right)',
  '\\invalidcommand{123}',
];
for (const displayMode of [false, true]) {
  for (const f of formulas) {
    const opts = { output: 'mathml', displayMode, throwOnError: false, strict: false };
    assert.equal(katexSlim.renderToString(f, opts), katexFull.renderToString(f, opts), `Mismatch for ${f} (display=${displayMode})`);
  }
}
console.log('OK');
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", node_script],
        cwd=str(ui_dir),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"KaTeX MathML parity test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "OK" in proc.stdout


def test_stage3_acyclic_module_dag_and_facade_function_budgets():
    import ast
    import re

    repo_root = Path(__file__).resolve().parents[1]

    # 1. Zero circular imports across concile/*.py
    py_graph = {}
    for p in sorted((repo_root / "concile").glob("*.py")):
        tree = ast.parse(p.read_text(encoding="utf-8"))
        deps = sorted({
            n.module.split(".")[1]
            for n in ast.walk(tree)
            if isinstance(n, ast.ImportFrom) and n.module and n.module.startswith("concile.")
        })
        py_graph[p.stem] = deps

    def _assert_acyclic(graph, label):
        visited, stack = set(), set()

        def dfs(node, path):
            visited.add(node)
            stack.add(node)
            for nxt in graph.get(node, ()):
                assert nxt not in stack, f"Circular import in {label}: {' -> '.join(path + [nxt])}"
                if nxt not in visited:
                    dfs(nxt, path + [nxt])
            stack.remove(node)

        for n in graph:
            if n not in visited:
                dfs(n, [n])

    _assert_acyclic(py_graph, "concile/*.py")

    # 2. Zero circular imports across ui/src/*.ts
    ts_graph = {}
    for p in sorted((repo_root / "ui" / "src").glob("*.ts")):
        txt = p.read_text(encoding="utf-8")
        ts_graph[p.stem] = sorted(set(re.findall(r"from\s+['\"]\.\/([^'\"]+)['\"]", txt)))
    _assert_acyclic(ts_graph, "ui/src/*.ts")

    # 3. Facades stay decomposed (prevent silent re-monolithization). The UI entry keeps its line cap; the
    #    Python facades and the control-plane services hold the G-arch function budget instead of a file cap:
    #    no function over `MAX_FUNCTION_LOC` unless it is a ratcheted `OVER_BUDGET_FUNCTIONS` entry, whose
    #    budget `test_concile_arch::test_function_loc_budget` enforces.
    assert len((repo_root / "ui" / "src" / "main.ts").read_text(encoding="utf-8").splitlines()) < 300
    from test_concile_arch import MAX_FUNCTION_LOC, OVER_BUDGET_FUNCTIONS, arch_report

    facades = [repo_root / "concile" / name for name in ("orchestrator.py", "event_log.py", "execution_ledger.py")]
    facades += [repo_root / "concile_server.py", *sorted((repo_root / "concile" / "services").glob("*.py"))]
    over = {
        f"{fn['file']}::{fn['function']}": fn["loc"]
        for path in facades
        for fn in arch_report.function_sizes(path, repo_root)
        if fn["loc"] > MAX_FUNCTION_LOC and f"{fn['file']}::{fn['function']}" not in OVER_BUDGET_FUNCTIONS
    }
    assert not over, f"facade/service functions over {MAX_FUNCTION_LOC} LOC (split them): {over}"

    # 4. Gate 3 regression test: optimisticRoomPatch works at runtime with zero unbound `...currentRoom` spreads
    dist_html = (repo_root / "ui" / "dist" / "concile.html").read_text(encoding="utf-8")
    assert "...currentRoom" not in dist_html
    if not (_NODE and _ESBUILD.exists()):
        return
    node_script = r"""
import esbuild from 'esbuild';
import assert from 'node:assert/strict';

const built = await esbuild.build({
  stdin: {
    contents: 'export { optimisticRoomPatch } from "./src/actions.ts"; export { S, ST, store, registerUiHooks } from "./src/state.ts";',
    resolveDir: process.cwd(),
    loader: 'ts',
  },
  bundle: true,
  format: 'esm',
  platform: 'node',
  write: false,
});
const modUrl = 'data:text/javascript;base64,' + Buffer.from(built.outputFiles[0].text).toString('base64');
const { optimisticRoomPatch, ST, store, registerUiHooks } = await import(modUrl);

const calls = [];
registerUiHooks({
  relayoutHistory: () => calls.push('relayout'),
  updateSidebar: () => calls.push('sidebar'),
  updateHeader: () => calls.push('header'),
  updateProviderPanel: () => calls.push('provider'),
  updateMentionBar: () => calls.push('mention'),
});
const room = {
  room_id: 'r1',
  title: 'Test',
  workspace_path: '/tmp',
  active_seats: ['codex'],
  seat_configs: [],
  layout: 'stream',
  default_access_mode: 'ask',
  updated_at: 1,
};
store.set({ allRooms: [room] });
store.set({ currentRoom: room });
optimisticRoomPatch('r1', { layout: 'split', pinned: true });
assert.equal(ST.currentRoom.layout, 'split');
assert.equal(ST.currentRoom.pinned, true);
assert.equal(ST.allRooms[0].layout, 'split');
assert.deepEqual(calls, ['relayout', 'sidebar', 'header', 'provider', 'mention']);
console.log('OPTIMISTIC_OK');
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", node_script],
        cwd=str(repo_root / "ui"),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"optimisticRoomPatch test failed:\n{proc.stdout}\n{proc.stderr}"
    assert "OPTIMISTIC_OK" in proc.stdout


# --------------------------------------------------------------------------- control-plane coupling (4D)

_CONTROL_PLANE = ("concile.orchestrator", "concile.server_dispatch", "concile.services", "concile.turns")
_SERVICE_KERNEL = {"concile.services", "concile.services.ports", "concile.services.runtime"}


def _import_time_nodes(tree):
    """Every node that runs at import time (function bodies are deferred; class bodies and blocks are not)."""
    import ast

    todo = list(ast.iter_child_nodes(tree))
    while todo:
        node = todo.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            todo.extend(ast.iter_child_nodes(node))


def _concile_import_graph(repo_root: Path, *, import_time_only: bool) -> dict:
    """Full-module import graph of `concile/` (`import_time_only`: module-level imports, no deferred ones)."""
    import ast

    files = {}
    for p in (repo_root / "concile").rglob("*.py"):
        parts = p.relative_to(repo_root).with_suffix("").parts
        files[".".join(parts[:-1] if parts[-1] == "__init__" else parts)] = p
    graph = {}
    for name, path in files.items():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        package = name if path.name == "__init__.py" else name.rpartition(".")[0]
        deps = set()
        for node in (_import_time_nodes(tree) if import_time_only else ast.walk(tree)):
            if isinstance(node, ast.ImportFrom):
                base = package.split(".")[: len(package.split(".")) - node.level + 1] if node.level else []
                mod = ".".join(base + [node.module]) if node.module and base else (node.module or ".".join(base))
                for alias in node.names:
                    if f"{mod}.{alias.name}" in files:
                        deps.add(f"{mod}.{alias.name}")
                    elif mod in files:
                        deps.add(mod)
            elif isinstance(node, ast.Import):
                deps.update(alias.name for alias in node.names if alias.name in files)
        deps.discard(name)
        graph[name] = deps
    return graph


def _import_cycles(graph: dict) -> list:
    """Strongly connected components with more than one module (Tarjan, iterative)."""
    index, low, on_stack, stack, cycles, counter = {}, {}, set(), [], [], [0]
    for root in graph:
        if root in index:
            continue
        work = [(root, iter(sorted(graph[root])))]
        index[root] = low[root] = counter[0]
        counter[0] += 1
        stack.append(root)
        on_stack.add(root)
        while work:
            node, it = work[-1]
            nxt = next(it, None)
            if nxt is not None:
                if nxt not in index:
                    index[nxt] = low[nxt] = counter[0]
                    counter[0] += 1
                    stack.append(nxt)
                    on_stack.add(nxt)
                    work.append((nxt, iter(sorted(graph.get(nxt, ())))))
                elif nxt in on_stack:
                    low[node] = min(low[node], index[nxt])
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[node])
            if low[node] == index[node]:
                comp = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    comp.append(member)
                    if member == node:
                        break
                if len(comp) > 1:
                    cycles.append(sorted(comp))
    return cycles


def test_control_plane_service_coupling():
    """4D: the orchestrator is a composition root over services that meet only through ports.

    * a service module imports from `concile.services` only `ports` and `runtime` (never another service);
    * outside `concile/services/`, only the composition root `concile/orchestrator.py` imports a service module;
    * the import-time module graph of `concile/` is acyclic, and no import cycle (deferred imports included)
      touches a control-plane module (orchestrator, server dispatch, services, turns);
    * `ConcileOrchestrator` has no mixin bases, and each service provides its port with the port's signatures.
    """
    import inspect

    from concile.services import autopilot, catalog, goals, instances, interactions, ports, rooms, scopes, slash
    from concile.services import turns as turn_service

    repo_root = Path(__file__).resolve().parents[1]
    graph = _concile_import_graph(repo_root, import_time_only=False)
    services = {m for m in graph if m.startswith("concile.services.") and m not in _SERVICE_KERNEL}
    assert {"concile.services.turns", "concile.services.autopilot", "concile.services.slash"} <= services
    for mod in sorted(services | _SERVICE_KERNEL):
        foreign = sorted(d for d in graph[mod] if d.startswith("concile.services") and d not in _SERVICE_KERNEL)
        assert not foreign, f"{mod} imports service modules {foreign}; name the collaborator by a port instead"
    importers = sorted(m for m, deps in graph.items() if deps & services and not m.startswith("concile.services"))
    assert importers == ["concile.orchestrator"], f"only the composition root wires services: {importers}"

    assert _import_cycles(_concile_import_graph(repo_root, import_time_only=True)) == []
    control_cycles = [c for c in _import_cycles(graph) if any(m.startswith(_CONTROL_PLANE) for m in c)]
    assert control_cycles == [], f"import cycles through the control plane: {control_cycles}"

    assert ConcileOrchestrator.__mro__ == (ConcileOrchestrator, object)
    assert not list((repo_root / "concile").glob("orchestrator_*mixin*.py"))
    provided = [
        (ports.TurnDispatcher, ConcileOrchestrator), (ports.ContinuationSink, ConcileOrchestrator),
        (ports.WaveOpener, ConcileOrchestrator), (ports.CatalogInstances, instances.InstanceService),
        (ports.SeatScopes, scopes.SeatScopeService), (ports.RoomWork, rooms.RoomWorkService),
        (ports.RoomControl, rooms.RoomControlService), (ports.Autopilot, autopilot.AutopilotService),
        (ports.Goals, goals.GoalService), (ports.Interactions, interactions.InteractionService),
        (ports.SlashCommands, slash.SlashService), (ports.SlashCatalog, catalog.CatalogService),
        (ports.WaveOpener, turn_service.TurnService), (ports.TurnDispatcher, turn_service.TurnService),
    ]
    for port, impl in provided:
        for name, member in inspect.getmembers(port):
            if name.startswith("_"):
                continue
            assert hasattr(impl, name), f"{impl.__name__} lacks {port.__name__}.{name}"
            if inspect.isfunction(member):
                want = [(p.name, p.kind) for p in inspect.signature(member).parameters.values() if p.name != "self"]
                got = [(p.name, p.kind) for p in inspect.signature(getattr(impl, name)).parameters.values()
                       if p.name != "self"]  # a staticmethod provides a port method too
                assert got == want, f"{impl.__name__}.{name}{got} does not match {port.__name__}.{name}{want}"
        source = inspect.getsource(impl)
        for attr in {a for klass in port.__mro__ for a in vars(klass).get("__annotations__", {})}:
            assert re.search(rf"self\.{attr}\b\s*(:[^=]*)?=", source), f"{impl.__name__} lacks {port.__name__}.{attr}"

def test_hermes_status_uses_worker_port_and_start_errors_stay_private(monkeypatch, tmp_path):
    from concile import worker

    monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CONCILE_LANG", "en")
    plugin = _load_hermes_plugin(monkeypatch, 8787)
    actual = "http://127.0.0.1:12345/"
    def handshake(client, *, expected_data_dir, timeout):
        assert expected_data_dir == tmp_path
        return {"server_version": "test", "http_url": actual}
    def fail_start(path, **kwargs):
        assert path == tmp_path and kwargs["http_port"] == 8787
        raise worker.WorkerError("private log tail")
    monkeypatch.setattr(worker.WorkerClient, "handshake", handshake)
    monkeypatch.setattr(worker, "ensure_worker_running", fail_start)
    status = plugin._handle_concile_command("status")
    assert actual in status and "active vtest" in status and plugin.CONCILE_URL not in status
    ok, message = plugin._ensure_http_server()
    assert not ok and "private log tail" not in message and "worker.log" in message
