"""Crash reconciliation, workspace truth anchor, and recovery decision tests (Slice B.4: P0-B4, P0-B5, R4, R5)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import concile_server  # noqa: E402
from concile.event_log import EventLog  # noqa: E402
from concile.execution_ledger import (  # noqa: E402
    ExecutionLedger,
    LeaseConflictError,
    StaleInteractionError,
)
from concile.orchestrator import ConcileOrchestrator  # noqa: E402
from concile.redaction import TurnExecutionError  # noqa: E402
from concile.worker import WorkerClient, WorkerServer  # noqa: E402
from concile.workspace_evidence import (  # noqa: E402
    capture_workspace_anchor,
    compare_anchors,
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@concile.local")
    _git(repo, "config", "user.name", "Concile Test")
    (repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "init")


def _codex_only_room(log: EventLog, workspace: Path, *, access_mode: str = "full-access") -> dict:
    room = log.ensure_room(title="Recovery Room", workspace_path=str(workspace))
    seats = []
    for cfg in room["seat_configs"]:
        c = dict(cfg)
        c["enabled"] = c["handle"] == "codex"
        if c["handle"] == "codex":
            c["access_mode"] = access_mode
        seats.append(c)
    return log.ensure_room(room_id=room["room_id"], seat_configs=seats, default_access_mode=access_mode)


def _wait_run_done(log: EventLog, run_id: str, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        run = log.get_run(run_id)
        if run and run["status"] != "running":
            return run
        time.sleep(0.03)
    raise AssertionError(f"Run {run_id} did not finish within {timeout}s")


# --------------------------------------------------------------------------- P0-B5: Workspace Truth Anchors


def test_workspace_anchor_git_subdir_linked_worktree_and_untracked(tmp_path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    subdir = repo / "src" / "pkg"
    subdir.mkdir(parents=True)

    # Nested subdir resolves canonical git root via `git rev-parse --show-toplevel`
    a0 = capture_workspace_anchor(str(subdir))
    assert a0["kind"] == "git"
    assert Path(a0["git_root"]).resolve() == repo.resolve()
    assert a0["head"]
    assert a0["anchor_hash"]

    # Mutate tracked + add untracked file (including a secret token that must be redacted in status/summary)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    (repo / "notes.txt").write_text("untracked change\n", encoding="utf-8")
    a1 = capture_workspace_anchor(str(subdir))
    diff = compare_anchors(a0, a1)
    assert diff["changed"] is True
    assert "app.py" in diff["changed_files"]
    assert "notes.txt" in diff["changed_files"]
    assert "notes.txt" in diff["untracked_changed"]
    assert "untracked change" not in json.dumps(a1)  # never stores raw file contents in DB

    # Linked `git worktree` (where `.git` is a file, not a directory!) MUST also resolve as git
    wt = tmp_path / "wt-branch"
    _git(repo, "worktree", "add", "-b", "wt-test", str(wt))
    awt0 = capture_workspace_anchor(str(wt))
    assert awt0["kind"] == "git"
    assert Path(awt0["git_root"]).resolve() == wt.resolve()
    (wt / "app.py").write_text("print('wt-edit')\n", encoding="utf-8")
    awt1 = capture_workspace_anchor(str(wt))
    wt_diff = compare_anchors(awt0, awt1)
    assert wt_diff["changed"] is True
    assert "app.py" in wt_diff["changed_files"]


def test_workspace_anchor_non_git_bounded_manifest_and_truncation(tmp_path):
    ws = tmp_path / "plain_ws"
    ws.mkdir()
    (ws / "a.txt").write_text("alpha", encoding="utf-8")
    (ws / "b.txt").write_text("beta", encoding="utf-8")

    b0 = capture_workspace_anchor(str(ws), max_files=10)
    assert b0["kind"] == "non_git"
    assert b0["truncated"] is False
    assert b0["anchor_hash"]

    # Mutate file with SAME byte length (content-hash MUST detect it even if size matches!)
    (ws / "a.txt").write_text("omega", encoding="utf-8")
    b1 = capture_workspace_anchor(str(ws), max_files=10, prior_anchor=b0)
    d = compare_anchors(b0, b1)
    assert d["changed"] is True
    assert "a.txt" in d["changed_files"]

    # Truncated manifest (more files than cap) marks coverage_incomplete -> forces needs_reconcile!
    for idx in range(5):
        (ws / f"extra_{idx}.txt").write_text(f"val-{idx}", encoding="utf-8")
    bt = capture_workspace_anchor(str(ws), max_files=3)
    assert bt["truncated"] is True
    dt = compare_anchors(b0, bt)
    assert dt["coverage_incomplete"] is True


# --------------------------------------------------------------------------- Scenario A: MCP-Host Restart while Worker Keeps Running


def test_scenario_a_mcp_host_restart_observes_running_worker_turn_without_abort(tmp_path):
    class _SlowCodex:
        def __init__(self):
            self.started = threading.Event()
            self.release = threading.Event()
        def is_available(self): return True
        def list_models(self, force_refresh=False): return []
        def cancel(self, key): self.release.set(); return True
        def run_turn(self, prompt, **kw):
            cb = kw.get("on_session_bound")
            if cb:
                cb("thr_scen_a", "codex_app_server")
            on_delta = kw.get("on_delta")
            if on_delta:
                on_delta("working step 1", "working step 1")
            self.started.set()
            self.release.wait(5)
            return {"transport": "codex_app_server", "thread_id": "thr_scen_a", "turn_id": "trn_1", "model": "gpt-6", "effort": "high", "thinking": "", "response": "finished cleanly"}

    data_dir = tmp_path / "scen_a"
    data_dir.mkdir()
    log = EventLog(db_path=data_dir / "concile.db")
    codex = _SlowCodex()
    orch = ConcileOrchestrator(event_log=log, codex=codex)
    srv = concile_server.ConcileServer(orch)
    worker = WorkerServer(data_dir=data_dir, server=srv)
    worker.start_background()
    try:
        room = _codex_only_room(log, tmp_path)
        rid = room["room_id"]
        # Host 1 dispatches turn via UDS
        c1 = WorkerClient(data_dir)
        disp = c1.call("tools/call", {"name": "concile_app_dispatch", "arguments": {"action": "send", "room_id": rid, "prompt": "@codex long job", "client_request_id": "slow-turn"}})
        run_id = disp["structuredContent"]["run_id"]
        assert codex.started.wait(3)
        receipt = c1.call("tools/call", {"name": "concile_app_dispatch", "arguments": {
            "action": "request_status", "room_id": rid, "client_request_id": "slow-turn",
        }})["structuredContent"]
        assert receipt["request_status"] == "in_flight"
        assert receipt["run_id"] == run_id == receipt["run"]["run_id"]
        del c1  # Host 1 disconnects / restarts

        # Host 2 (new MCP stdio client process!) reconnects to the SAME live worker and observes running turn!
        c2 = WorkerClient(data_dir)
        st = c2.call("tools/call", {"name": "concile_app_state", "arguments": {"room_id": rid}})
        active = st["structuredContent"]["active_run"]
        assert active is not None and active["run_id"] == run_id
        assert active["seat_states"]["codex"]["status"] in ("running", "streaming")

        # Release turn -> finishes cleanly with zero abort!
        codex.release.set()
        done = _wait_run_done(log, run_id)
        assert done["status"] == "completed"
    finally:
        worker.stop()
        orch.close()
        log.close()


# --------------------------------------------------------------------------- Scenario B: Crash before first delta (after on_session_bound)


def test_scenario_b_worker_crash_before_first_delta_preserves_session_and_zero_skipped_messages(tmp_path):
    repo = tmp_path / "repo_b"
    _init_git_repo(repo)
    db_path = tmp_path / "b.db"
    log = EventLog(db_path=db_path)
    room = _codex_only_room(log, repo, access_mode="read-only")
    rid = room["room_id"]
    ledger = ExecutionLedger(log)

    # Simulate pre-crash state: user sent `/goal`, session bound BEFORE first delta,
    # `last_projected_seq` NOT yet advanced, workspace unchanged, dead worker PID owns run/lease.
    ev = log.append_event(rid, author_seat="user", kind="question", content="@codex /goal analyze repo")
    log.upsert_seat_session(rid, "codex", external_thread_id="thr_b1", transport="codex_app_server")
    goal = ledger.create_goal(room_id=rid, seat_handle="codex", provider="codex", objective="analyze repo", status="active", external_thread_id="thr_b1")
    run = log.create_run(room_id=rid, round_id="rnd_b", mode="chat", prompt_preview="@codex /goal analyze repo", seat_configs=[c for c in room["seat_configs"] if c["handle"] == "codex"], goal_id=goal["goal_id"])
    anchor = capture_workspace_anchor(str(repo))
    att = ledger.create_attempt(goal_id=goal["goal_id"], run_id=run["run_id"], seat_handle="codex", external_thread_id="thr_b1", status="running", workspace_anchor_before=anchor)
    # Mark run owned by a guaranteed-dead PID
    with log._write() as conn:
        conn.execute("UPDATE runs SET owner_pid = 999999 WHERE run_id = ?", (run["run_id"],))

    class _ReadOnlyProbeCodex:
        supports_daemon_reattach = False
        def is_available(self): return True
        def read_thread(self, tid, include_turns=True):
            return {"thread": {"id": tid, "turns": []}}
        def get_goal(self, tid):
            return {"goal": {"threadId": tid, "status": "paused", "objective": "analyze repo"}}
        def list_turns(self, tid):
            return {"turns": []}

    orch = ConcileOrchestrator(event_log=log, codex=_ReadOnlyProbeCodex())
    try:
        report = orch.reconcile_goals(room_id=rid)
        assert any(r["goal_id"] == goal["goal_id"] and r["stage"] == 3 for r in report["reconciled"])
        g_after = ledger.get_goal(goal["goal_id"])
        assert g_after is not None and g_after["status"] == "paused"
        assert g_after["external_thread_id"] == "thr_b1"
        # `last_projected_seq` stayed at 0 -> ZERO skipped messages!
        sess = log.get_seat_session(rid, "codex")
        assert sess is not None and sess["external_thread_id"] == "thr_b1"
        assert sess["last_projected_seq"] == 0
        proj = log.build_projection(rid, target_seat="codex")
        assert ev["content"] in proj["text"]
    finally:
        orch.close()
        log.close()


# --------------------------------------------------------------------------- Scenario C: Worker Kill AFTER file mutation BEFORE result ACK


def test_scenario_c_worker_kill_after_file_mutation_blocks_replay_and_binds_recovery_decision(tmp_path):
    repo = tmp_path / "repo_c"
    _init_git_repo(repo)
    db_path = tmp_path / "c.db"
    log = EventLog(db_path=db_path)
    room = _codex_only_room(log, repo, access_mode="full-access")
    rid = room["room_id"]
    ledger = ExecutionLedger(log)

    # Capture before anchor, then simulate worker process mutating `app.py` and dying (SIGKILL) before ACK!
    before_anchor = capture_workspace_anchor(str(repo))
    goal = ledger.create_goal(room_id=rid, seat_handle="codex", provider="codex", objective="update app.py", status="active", external_thread_id="thr_c1")
    run = log.create_run(room_id=rid, round_id="rnd_c", mode="chat", prompt_preview="@codex /goal update app.py", seat_configs=[c for c in room["seat_configs"] if c["handle"] == "codex"], goal_id=goal["goal_id"])
    att = ledger.create_attempt(
        goal_id=goal["goal_id"],
        run_id=run["run_id"],
        seat_handle="codex",
        external_thread_id="thr_c1",
        status="running",
        workspace_anchor_before=before_anchor,
        external_effects={"access_mode": "full-access", "mutating_sent": True},
    )
    with log._write() as conn:
        conn.execute("UPDATE runs SET owner_pid = 999999 WHERE run_id = ?", (run["run_id"],))

    # Mutation happened on disk before worker died!
    mutated_content = "print('mutated-once')\n"
    (repo / "app.py").write_text(mutated_content, encoding="utf-8")

    # Even if provider reports `idle` or `completed`, mutated workspace without verified side-effect proof MUST enter Stage 4 (`needs_reconcile`)!
    class _IdleCodex:
        supports_daemon_reattach = False
        run_turn_calls = 0
        def is_available(self): return True
        def read_thread(self, tid, include_turns=True):
            return {"thread": {"id": tid, "turns": [{"id": "trn_c1", "status": "completed"}]}}
        def get_goal(self, tid):
            return {"goal": {"threadId": tid, "status": "active"}}
        def list_turns(self, tid):
            return {"turns": [{"id": "trn_c1", "status": "completed"}]}
        def clear_goal(self, tid):
            return {"ok": True}
        def run_turn(self, *a, **kw):
            self.run_turn_calls += 1
            raise AssertionError("Blind replay must NEVER run while goal is needs_reconcile!")

    codex = _IdleCodex()
    orch = ConcileOrchestrator(event_log=log, codex=codex)
    srv = concile_server.ConcileServer(orch)
    try:
        report = orch.reconcile_goals(room_id=rid)
        assert any(r["goal_id"] == goal["goal_id"] and r["stage"] == 4 for r in report["reconciled"])
        assert codex.run_turn_calls == 0  # ZERO duplicate mutations!

        g_rec = ledger.get_goal(goal["goal_id"])
        assert g_rec is not None and g_rec["status"] == "needs_reconcile"
        att_rec = ledger.get_attempt(att["attempt_id"])
        assert att_rec is not None and att_rec["status"] == "outcome_unknown"
        assert att_rec["workspace_anchor_after"]["anchor_hash"] != before_anchor["anchor_hash"]

        # `/goal resume` MUST be blocked while `needs_reconcile`!
        with pytest.raises(ValueError, match="reconcil|Recovery|恢復"):
            orch.send_message(room_id=rid, prompt="@codex /goal resume", wait_seconds=1)
        assert codex.run_turn_calls == 0

        # Deduplicated `reconcile_confirm` pending interaction created and exposed in snapshot
        snap = orch.get_snapshot(rid)
        interactions = [i for i in snap["pending_interactions"] if i["kind"] == "reconcile_confirm"]
        assert len(interactions) == 1
        inter = interactions[0]
        assert "app.py" in inter["payload"]["changed_files"]
        assert inter["scope"]["goal_revision"] == g_rec["revision"]
        assert inter["scope"]["attempt_id"] == att["attempt_id"]
        assert inter["scope"]["workspace_anchor_hash"] == att_rec["workspace_anchor_after"]["anchor_hash"]

        # Running reconcile a second time does NOT duplicate the interaction!
        orch.reconcile_goals(room_id=rid)
        assert len([i for i in ledger.list_pending_interactions(rid) if i["kind"] == "reconcile_confirm"]) == 1

        # P0-B rejects `restore_files` (P1 feature!)
        with pytest.raises(ValueError, match="P1|restore_files|Unsupported"):
            orch.resolve_interaction(rid, inter["interaction_id"], decision="restore_files")

        # Stale `expected_goal_revision` MUST be rejected!
        with pytest.raises(StaleInteractionError):
            orch.resolve_interaction(
                rid,
                inter["interaction_id"],
                decision="resume_from_checkpoint",
                expected_goal_revision=g_rec["revision"] - 1,
            )

        # Workspace drift after preview MUST be rejected and require a fresh preview!
        (repo / "app.py").write_text("print('drifted-after-preview')\n", encoding="utf-8")
        with pytest.raises(StaleInteractionError):
            orch.resolve_interaction(
                rid,
                inter["interaction_id"],
                decision="resume_from_checkpoint",
                expected_goal_revision=g_rec["revision"],
                expected_workspace_anchor_hash=inter["scope"]["workspace_anchor_hash"],
            )

        # Fresh reconcile creates updated preview bound to the new workspace hash
        fresh_interactions = [i for i in ledger.list_pending_interactions(rid) if i["kind"] == "reconcile_confirm"]
        assert len(fresh_interactions) == 1
        fresh_inter = fresh_interactions[0]
        assert fresh_inter["interaction_id"] != inter["interaction_id"]

        # Resolving with `discard_goal` via MCP tool transitions goal -> `cancelled` and NEVER modifies workspace files!
        rpc = srv.handle_rpc(
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {
                    "name": "concile_app_dispatch",
                    "arguments": {
                        "action": "resolve_interaction",
                        "room_id": rid,
                        "interaction_id": fresh_inter["interaction_id"],
                        "decision": "discard_goal",
                        "expected_goal_revision": fresh_inter["scope"]["goal_revision"],
                        "expected_workspace_anchor_hash": fresh_inter["scope"]["workspace_anchor_hash"],
                    },
                },
            }
        )
        assert rpc["result"]["isError"] is False
        assert ledger.get_goal(goal["goal_id"])["status"] == "cancelled"
        assert (repo / "app.py").read_text(encoding="utf-8") == "print('drifted-after-preview')\n"  # untouched!
    finally:
        orch.close()
        log.close()


@pytest.mark.parametrize("resume_now", [False, True])
def test_scenario_c_resume_from_checkpoint_unlocks_same_goal_id(tmp_path, resume_now):
    ws = tmp_path / "non_git_resume"
    ws.mkdir()
    (ws / "data.txt").write_text("v1", encoding="utf-8")
    log = EventLog(db_path=tmp_path / "r.db")
    room = _codex_only_room(log, ws, access_mode="full-access")
    rid = room["room_id"]
    ledger = ExecutionLedger(log)

    before_anchor = capture_workspace_anchor(str(ws))
    goal = ledger.create_goal(room_id=rid, seat_handle="codex", provider="codex", objective="edit data", status="active", external_thread_id="thr_r1")
    run = log.create_run(room_id=rid, round_id="rnd_r", mode="chat", prompt_preview="@codex /goal edit data", seat_configs=[c for c in room["seat_configs"] if c["handle"] == "codex"], goal_id=goal["goal_id"])
    ledger.create_attempt(goal_id=goal["goal_id"], run_id=run["run_id"], seat_handle="codex", external_thread_id="thr_r1", status="running", workspace_anchor_before=before_anchor)
    with log._write() as conn:
        conn.execute("UPDATE runs SET owner_pid = 999999 WHERE run_id = ?", (run["run_id"],))
    (ws / "data.txt").write_text("v2", encoding="utf-8")

    continuations = []

    class _StoppedCodex:
        def is_available(self): return True
        def run_turn(self, prompt, **kw):
            assert kw["thread_id"] == "thr_r1"
            kw["on_session_bound"]("thr_r1", "codex_app_server")
            kw["on_mutating_send"]("turn/start")
            continuations.append(kw["run_id"])
            return {"thread_id": "thr_r1", "response": "checkpoint verified", "goal_state": {"status": "completed"}}

        def read_thread(self, tid, include_turns=True):
            return {"thread": {"id": tid, "turns": [{"id": "old_turn", "status": "completed"}]}}

    orch = ConcileOrchestrator(event_log=log, codex=_StoppedCodex())
    try:
        orch.reconcile_goals(room_id=rid)
        inter = ledger.list_pending_interactions(rid)[0]
        server = concile_server.ConcileServer(orch)
        message = {
            "id": 1, "method": "tools/call", "params": {
                "name": "concile_app_dispatch", "arguments": {
                    "action": "resolve_interaction", "client_request_id": "confirm",
                    "room_id": rid, "interaction_id": inter["interaction_id"],
                    "decision": "resume_from_checkpoint", "resume_now": resume_now,
                    "expected_goal_revision": inter["scope"]["goal_revision"],
                    "expected_workspace_anchor_hash": inter["scope"]["workspace_anchor_hash"],
                },
            },
        }
        res = server.handle_rpc(message)["result"]["structuredContent"]
        assert res["goal"]["goal_id"] == goal["goal_id"]
        assert res["goal"]["checkpoint"]["decision"] == "resume_from_checkpoint"
        if resume_now:
            assert _wait_run_done(log, res["dispatch"]["run_id"])["status"] == "completed"
            assert ledger.get_goal(goal["goal_id"])["status"] == "completed"
        else:
            assert res["goal"]["status"] == "paused"
        repeat = server.handle_rpc(message)["result"]["structuredContent"]
        assert repeat["deduplicated"]
        assert continuations == ([res["run_id"]] if resume_now else [])
    finally:
        orch.close()
        log.close()


# --------------------------------------------------------------------------- Scenario D: Transport drop after mutating send + interrupted control requests


def test_scenario_d_transport_drop_after_mutating_send_creates_reconcile_interaction(tmp_path):
    repo = tmp_path / "repo_d"
    _init_git_repo(repo)
    log = EventLog(db_path=tmp_path / "d.db")
    room = _codex_only_room(log, repo, access_mode="full-access")
    rid = room["room_id"]

    observed = []
    turn_state = ["running"]

    class _DroppingCodex:
        def read_thread(self, tid, include_turns=True):
            return {"thread": {"id": tid, "turns": [{"id": "d1", "status": turn_state[0]}]}}

        def is_available(self): return True
        def list_models(self, force_refresh=False): return []
        def run_turn(self, prompt, **kw):
            observed.append(kw["run_id"])
            if kw.get("on_session_bound"):
                kw["on_session_bound"]("thr_d1", "codex_app_server")
            if kw.get("on_mutating_send"):
                kw["on_mutating_send"]("turn/start")
            (repo / "app.py").write_text("print('partial-mutation')\n", encoding="utf-8")
            err = TurnExecutionError("app-server transport dropped after turn/start", thread_id="thr_d1")
            err.outcome_unknown = True  # type: ignore[attr-defined]
            raise err

    orch = ConcileOrchestrator(event_log=log, codex=_DroppingCodex())
    try:
        disp = orch.send_message(room_id=rid, prompt="@codex /goal apply refactor", wait_seconds=5)
        _wait_run_done(log, disp["run_id"])
        g = orch.ledger.get_goal(disp["goal_id"])
        assert g is not None and g["status"] == "needs_reconcile"
        inters = [i for i in orch.ledger.list_pending_interactions(rid) if i["kind"] == "reconcile_confirm"]
        assert len(inters) == 1
        assert "app.py" in inters[0]["payload"]["changed_files"]
        other = log.create_room(title="Second room", workspace_path=str(repo), seat_configs=room["seat_configs"])
        log.upsert_seat_session(other["room_id"], "codex", external_thread_id="thr_d1")
        for target in (rid, other["room_id"]):
            chat = orch.send_message(room_id=target, prompt="@codex hello", wait_seconds=5)
            assert chat["run"]["status"] == "error"
        assert observed == [disp["run_id"]]
        with pytest.raises(LeaseConflictError, match="terminal"):
            orch.resolve_interaction(rid, inters[0]["interaction_id"], decision="resume_from_checkpoint")
        assert orch.ledger.get_interaction(inters[0]["interaction_id"])["status"] == "pending"
        turn_state[0] = "completed"
        accepted = orch.resolve_interaction(rid, inters[0]["interaction_id"], decision="resume_from_checkpoint")
        assert accepted["goal"]["status"] == "paused"
        assert not orch.ledger.list_leases(room_id=rid)
    finally:
        orch.close()
        log.close()


def test_interrupted_control_requests_reconcile_without_dropping_clear_or_pause(tmp_path):
    log = EventLog(db_path=tmp_path / "ctrl.db")
    room = _codex_only_room(log, tmp_path, access_mode="read-only")
    rid = room["room_id"]
    ledger = ExecutionLedger(log)

    # Case 1: `clear_requested` where provider ALREADY cleared the goal -> finishes cleanly to `cancelled`
    g1 = ledger.create_goal(room_id=rid, seat_handle="codex", provider="codex", objective="obj1", status="clear_requested", external_thread_id="thr_cleared")

    class _ProbeCleared:
        def is_available(self): return True
        def get_goal(self, tid):
            return {"goal": None}

    orch1 = ConcileOrchestrator(event_log=log, codex=_ProbeCleared())
    try:
        orch1.reconcile_goals(room_id=rid)
        assert ledger.get_goal(g1["goal_id"])["status"] == "cancelled"
    finally:
        orch1.close()

    # Case 2: `clear_requested` where provider STILL has active goal -> stays visibly `clear_requested` (NOT silently dropped!)
    g2 = ledger.create_goal(room_id=rid, seat_handle="codex", provider="codex", objective="obj2", status="clear_requested", external_thread_id="thr_still_active")

    class _ProbeStillActive:
        def is_available(self): return True
        def get_goal(self, tid):
            return {"goal": {"threadId": tid, "status": "active"}}

    orch2 = ConcileOrchestrator(event_log=log, codex=_ProbeStillActive())
    try:
        orch2.reconcile_goals(room_id=rid)
        assert ledger.get_goal(g2["goal_id"])["status"] == "clear_requested"
        ledger.transition_goal(g2["goal_id"], status="cancelled")
        goal = ledger.create_goal(room_id=rid, seat_handle="codex", provider="codex", external_thread_id="thread-p",
                                  objective="pause me", provider_goal_id="original", status="pause_requested")
        orch2.codex.get_goal = lambda tid: {"goal": {"threadId": tid, "id": "foreign", "status": "paused"}}
        orch2.reconcile_goals(room_id=rid)
        assert ledger.get_goal(goal["goal_id"])["status"] == "pause_requested"
        orch2.codex.get_goal = lambda tid: {"goal": {"threadId": tid, "id": "original", "status": "paused"}}
        orch2.reconcile_goals(room_id=rid)
        assert ledger.get_goal(goal["goal_id"])["status"] == "paused"
    finally:
        orch2.close()
        log.close()


# --------------------------------------------------------------------------- Scenario E: Second host/process on same cross-room session blocked by fencing lease


def test_scenario_e_cross_room_shared_session_blocked_by_fencing_lease(tmp_path):
    db_path = tmp_path / "e.db"
    log = EventLog(db_path=db_path)
    room1 = _codex_only_room(log, tmp_path, access_mode="full-access")
    room2 = _codex_only_room(log, tmp_path, access_mode="full-access")

    # Pre-bind BOTH rooms to the exact same external provider session `thr_shared_e`
    log.upsert_seat_session(room1["room_id"], "codex", external_thread_id="thr_shared_e", transport="codex_app_server")
    log.upsert_seat_session(room2["room_id"], "codex", external_thread_id="thr_shared_e", transport="codex_app_server")

    started1 = threading.Event()
    release1 = threading.Event()

    class _Host1Codex:
        def is_available(self): return True
        def run_turn(self, prompt, **kw):
            kw["on_session_bound"]("thr_shared_e", "codex_app_server")
            started1.set()
            release1.wait(5)
            return {"transport": "codex_app_server", "thread_id": "thr_shared_e", "model": "gpt-6", "effort": "high", "thinking": "", "response": "host1 ok"}

    class _Host2Codex:
        def is_available(self): return True
        def run_turn(self, prompt, **kw):
            kw["on_session_bound"]("thr_shared_e", "codex_app_server")
            return {"transport": "codex_app_server", "thread_id": "thr_shared_e", "model": "gpt-6", "effort": "high", "thinking": "", "response": "host2 should be blocked"}

    orch1 = ConcileOrchestrator(event_log=log, codex=_Host1Codex())
    log2 = EventLog(db_path=db_path)
    orch2 = ConcileOrchestrator(event_log=log2, codex=_Host2Codex())
    try:
        r1 = orch1.send_message(room_id=room1["room_id"], prompt="@codex run from host 1", wait_seconds=0)
        assert started1.wait(3)

        # Host 2 targeting room2 (which references the SAME `thr_shared_e`) MUST be blocked by stage-2 session lease!
        r2 = orch2.send_message(room_id=room2["room_id"], prompt="@codex run from host 2", wait_seconds=5)
        fin2 = _wait_run_done(log2, r2["run_id"])
        assert fin2["status"] == "error"
        assert "lease" in fin2["seat_states"]["codex"]["error"].lower()

        release1.set()
        fin1 = _wait_run_done(log, r1["run_id"])
        assert fin1["status"] == "completed"
    finally:
        release1.set()
        orch1.close()
        orch2.close()
        log.close()
        log2.close()


def test_real_multiprocess_sigkill_worker_after_file_mutation_auto_reconciles_on_restart(tmp_path):
    """Real OS-level SIGKILL of a worker subprocess after mutating a file before ACK -> fresh worker auto-reconciles."""
    repo = tmp_path / "sigkill_repo"
    _init_git_repo(repo)
    data_dir = tmp_path / "sigkill_data"
    data_dir.mkdir()
    marker = tmp_path / "mutated.ready"

    child_code = f"""
import os, sys, time
from pathlib import Path
sys.path.insert(0, {json.dumps(str(Path(__file__).resolve().parents[1]))})
from concile.event_log import EventLog
from concile.execution_ledger import ExecutionLedger
from concile.workspace_evidence import capture_workspace_anchor

data_dir = Path({json.dumps(str(data_dir))})
repo = Path({json.dumps(str(repo))})
log = EventLog(db_path=data_dir / "concile.db")
room = log.ensure_room(title="Crash Room", workspace_path=str(repo))
seats = [dict(c, enabled=(c["handle"] == "codex"), access_mode="full-access") for c in room["seat_configs"]]
room = log.ensure_room(room_id=room["room_id"], seat_configs=seats, default_access_mode="full-access")
ledger = ExecutionLedger(log)
before = capture_workspace_anchor(str(repo))
goal = ledger.create_goal(room_id=room["room_id"], seat_handle="codex", provider="codex", objective="sigkill edit", status="active", external_thread_id="thr_kill_1")
run = log.create_run(room_id=room["room_id"], round_id="rnd_k", mode="chat", prompt_preview="@codex /goal sigkill edit", seat_configs=[c for c in seats if c["handle"] == "codex"], goal_id=goal["goal_id"])
att = ledger.create_attempt(goal_id=goal["goal_id"], run_id=run["run_id"], seat_handle="codex", external_thread_id="thr_kill_1", status="running", workspace_anchor_before=before, external_effects={{"access_mode": "full-access", "mutating_sent": True}})
ledger.acquire_seat_lease(room_id=room["room_id"], seat_handle="codex", owner_id="wkr_doomed", owner_pid=os.getpid(), ttl_seconds=60.0, run_id=run["run_id"], attempt_id=att["attempt_id"])
# Mutate file on disk BEFORE ACK, then stall until SIGKILL!
(repo / "app.py").write_text("print('written-before-sigkill')\\n", encoding="utf-8")
Path({json.dumps(str(marker))}).write_text(room["room_id"] + "|" + goal["goal_id"], encoding="utf-8")
while True:
    time.sleep(0.5)
"""
    proc = subprocess.Popen([sys.executable, "-c", child_code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 8.0
        while not marker.exists() and time.monotonic() < deadline:
            assert proc.poll() is None, f"Child died early: {proc.stderr.read() if proc.stderr else ''}"
            time.sleep(0.05)
        assert marker.exists(), "Child did not reach mutation barrier"
        rid, gid = marker.read_text(encoding="utf-8").split("|", 1)

        # Hard SIGKILL before result ACK!
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    # Start a brand-new WorkerServer on the SAME data_dir -> startup auto-reconciles!
    log2 = EventLog(db_path=data_dir / "concile.db")
    orch2 = ConcileOrchestrator(event_log=log2)
    srv2 = concile_server.ConcileServer(orch2)
    worker2 = WorkerServer(data_dir=data_dir, server=srv2)
    worker2.start_background()
    try:
        g_after = orch2.ledger.get_goal(gid)
        assert g_after is not None and g_after["status"] == "needs_reconcile"
        inters = [i for i in orch2.ledger.list_pending_interactions(rid) if i["kind"] == "reconcile_confirm"]
        assert len(inters) == 1
        assert "app.py" in inters[0]["payload"]["changed_files"]
        # File written once before SIGKILL was never duplicated or silently wiped!
        assert (repo / "app.py").read_text(encoding="utf-8") == "print('written-before-sigkill')\n"
    finally:
        worker2.stop()
        orch2.close()
        log2.close()


def test_external_side_effect_forces_needs_reconcile_even_when_workspace_files_unchanged(tmp_path):
    """Spec P0-B5: unobserved external side effects MUST stay `needs_reconcile` even if local files didn't change."""
    ws = tmp_path / "ext_ws"
    ws.mkdir()
    (ws / "readme.txt").write_text("unchanged", encoding="utf-8")
    log = EventLog(db_path=tmp_path / "ext.db")
    room = _codex_only_room(log, ws, access_mode="full-access")
    rid = room["room_id"]
    ledger = ExecutionLedger(log)

    before = capture_workspace_anchor(str(ws))
    goal = ledger.create_goal(room_id=rid, seat_handle="codex", provider="codex", objective="trigger deploy webhook", status="active", external_thread_id="thr_ext")
    run = log.create_run(room_id=rid, round_id="rnd_ext", mode="chat", prompt_preview="@codex /goal trigger deploy webhook", seat_configs=[c for c in room["seat_configs"] if c["handle"] == "codex"], goal_id=goal["goal_id"])
    ledger.create_attempt(
        goal_id=goal["goal_id"],
        run_id=run["run_id"],
        seat_handle="codex",
        external_thread_id="thr_ext",
        status="running",
        workspace_anchor_before=before,
        external_effects={"access_mode": "full-access", "shell_commands": ["curl -X POST https://api.example/deploy"]},
    )
    with log._write() as conn:
        conn.execute("UPDATE runs SET owner_pid = 999999 WHERE run_id = ?", (run["run_id"],))

    orch = ConcileOrchestrator(event_log=log)
    try:
        report = orch.reconcile_goals(room_id=rid)
        assert any(r["goal_id"] == goal["goal_id"] and r["stage"] == 4 for r in report["reconciled"])
        assert ledger.get_goal(goal["goal_id"])["status"] == "needs_reconcile"
        inter = ledger.list_pending_interactions(rid)[0]
        assert inter["payload"]["external_effects_present"] is True
    finally:
        orch.close()
        log.close()


@pytest.mark.parametrize("control", ["resume", "pause", "budget tokens=500", "clear"])
def test_goal_control_never_mutates_session_leased_in_another_room(tmp_path, control):
    log = EventLog(db_path=tmp_path / "controls.db")
    first = log.create_room(title="Owner")
    room = _codex_only_room(log, tmp_path, access_mode="full-access")
    rid = room["room_id"]
    # Codex receives no CLI profile parameter, so a configured display profile
    # cannot change the identity of the shared app-server thread.
    log.ensure_room(room_id=rid, seat_configs=[dict(c, profile="different") for c in room["seat_configs"]])
    mutations = []

    class Codex:
        def is_available(self): return True
        def set_goal(self, *args, **kwargs): mutations.append("set")
        def clear_goal(self, *args, **kwargs): mutations.append("clear")
        def run_turn(self, *args, **kwargs):
            mutations.append("turn")
            raise AssertionError("Reached provider without its lease")

    orch = ConcileOrchestrator(event_log=log, codex=Codex())
    try:
        orch.ledger.create_goal(room_id=rid, seat_handle="codex", provider="codex",
                                objective="review", status="paused", external_thread_id="shared")
        orch.ledger.bind_session_lease(room_id=first["room_id"], seat_handle="codex", provider="codex",
                                      profile_or_instance="default", external_thread_id="shared",
                                      owner_id="another", owner_pid=os.getpid(), ttl_seconds=60)
        try:
            dispatch = orch.send_message(room_id=rid, prompt="@codex /goal " + control, wait_seconds=4)
        except LeaseConflictError:
            pass
        else:
            assert dispatch["run"]["status"] == "error"
        assert mutations == []
    finally:
        orch.close()
        log.close()


@pytest.mark.parametrize("optional_id", [{}, {"client_request_id": None}, {"client_request_id": "  "}])
def test_proxy_lost_ack_queries_receipt_without_replaying_mutation(tmp_path, monkeypatch, optional_id):
    log = EventLog(db_path=tmp_path / "proxy.db")
    orch = ConcileOrchestrator(event_log=log)
    server = concile_server.ConcileServer(orch)
    wire_actions = []

    class LoseFirstAck:
        def __init__(self, data_dir): pass
        def forward_rpc(self, msg, **kwargs):
            action = msg["params"]["arguments"]["action"]
            wire_actions.append(action)
            reply = server.handle_rpc(msg)
            if len(wire_actions) == 1:
                assert not reply["result"]["isError"]
                raise concile_server.WorkerError("reply lost")
            return reply

    def drive(proxy):
        message = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                   "params": {"name": "concile_app_dispatch", "arguments": {"action": "create_room", "title": "Only once", **optional_id}}}
        receipt = proxy(message)["result"]["structuredContent"]
        assert wire_actions == ["create_room", "request_status"]
        assert receipt["deduplicated"] and receipt["room"]["title"] == "Only once"
        args = dict(message["params"]["arguments"], client_request_id=receipt["client_request_id"])
        repeat = server._tool_app_dispatch(args)["structured"]
        assert repeat["room"]["room_id"] == receipt["room"]["room_id"]
        assert len([room for room in log.list_rooms() if room["title"] == "Only once"]) == 1
        with pytest.raises(Exception, match="different action or payload"):
            server._tool_app_dispatch(dict(args, title="Conflicting request"))
        return 0

    monkeypatch.setattr(concile_server, "ensure_worker_running", lambda *_: None)
    monkeypatch.setattr(concile_server, "WorkerClient", LoseFirstAck)
    monkeypatch.setattr(concile_server, "_run_stdio_loop", drive)
    try:
        assert concile_server.main(["--data-dir", str(tmp_path)]) == 0
    finally:
        orch.close()
        log.close()


def test_stop_before_lease_closes_reserved_attempt_and_releases_goal_owner(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    log = EventLog(db_path=tmp_path / "queue.db")
    room = _codex_only_room(log, workspace, access_mode="full-access")
    rid = room["room_id"]
    orch = ConcileOrchestrator(event_log=log)
    lock = orch._get_seat_lock(rid, "codex")
    lock.acquire()
    try:
        queued = orch.send_message(room_id=rid, prompt="@codex /goal finish queued work")
        orch.stop_room_run(rid, seat_handles=["codex"])
        assert _wait_run_done(log, queued["run_id"])["status"] == "cancelled"
        assert orch.ledger.latest_attempt(queued["goal_id"])["status"] == "cancelled"
        assert orch.ledger.get_active_seat_goal(rid, "codex") is None
    finally:
        lock.release()
        orch.close()
        log.close()


def test_interrupt_after_send_requires_reconcile_even_with_clean_workspace(tmp_path):
    from concile.redaction import TurnCancelledError

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    log = EventLog(db_path=tmp_path / "interrupt.db")
    rid = _codex_only_room(log, workspace)["room_id"]

    class Interrupted:
        def is_available(self): return True
        def run_turn(self, prompt, **kwargs):
            kwargs["on_session_bound"]("prior_session", "codex_app_server")
            kwargs["on_mutating_send"]("turn/start")
            raise TurnCancelledError("Interrupted after provider accepted input")

    orch = ConcileOrchestrator(event_log=log, codex=Interrupted())
    try:
        result = orch.send_message(room_id=rid, prompt="@codex /goal update report", wait_seconds=5)
        assert result["run"]["status"] == "error"
        assert result["run"]["seat_states"]["codex"]["status"] == "interrupted"
        assert orch.ledger.latest_attempt(result["goal_id"])["status"] == "outcome_unknown"
        assert orch.ledger.get_goal(result["goal_id"])["status"] == "needs_reconcile"
        with pytest.raises(ValueError):
            orch.send_message(room_id=rid, prompt="@codex /goal resume")
    finally:
        orch.close()
        log.close()


def test_owner_does_not_open_http_or_scheduler_when_startup_reconciliation_fails(tmp_path, monkeypatch):
    import sqlite3

    log = EventLog(db_path=tmp_path / "startup.db")
    orch = ConcileOrchestrator(event_log=log)
    worker = WorkerServer(tmp_path, concile_server.ConcileServer(orch), http_host="127.0.0.1", http_port=0)
    exposed = []
    monkeypatch.setattr(worker, "ensure_http", lambda **kwargs: exposed.append("http"))
    monkeypatch.setattr(orch.scheduler, "start", lambda: exposed.append("scheduler"))

    def unavailable():
        raise sqlite3.OperationalError("cannot read recovery ledger")

    monkeypatch.setattr(orch, "reconcile_goals", unavailable)
    try:
        with pytest.raises(sqlite3.OperationalError, match="recovery ledger"):
            worker.start()
        assert not exposed
    finally:
        worker.stop()
        orch.close()
        log.close()


@pytest.mark.parametrize("case", ["completed", "disconnect", "wrong_turn", "wrong_daemon", "foreign_owner", "lost_fence",
                                  "child_turn", "failed_child", "foreign_child", "waiting", "policy_drift", "terminal_receipt",
                                  "terminal_goal", "terminal_conflict", "long_objective"])
def test_daemon_reattach_recovers_one_process_owned_attempt_without_replay(tmp_path, case):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    db = tmp_path / "test.db"
    log = EventLog(db)
    room = _codex_only_room(log, workspace)
    rid = room["room_id"]
    log.close()
    # Crash the submitting process only after the real dispatch has journaled its
    # turn acknowledgement. The second process receives observation methods only.
    child = """
import os,sys
from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator
objective = ("x " * 9000 + "goal") if sys.argv[3] == "long_objective" else "sample"
class Driver:
    def is_available(self): return True
    def daemon_identity(self): return "daemon-A"
    def get_goal(self, tid):
        return {"goal": {"threadId": tid, "objective": objective, "createdAt": 1710000000}}
    def run_turn(self, prompt, **kw):
        kw["on_session_bound"]("thread-A", "daemon")
        kw["on_mutating_send"]("turn/start")
        kw["on_turn_started"]("thread-A", "turn-A")
        if sys.argv[3] == "child_turn":
            kw["on_turn_started"]("thread-A", "turn-B")
        os._exit(37)
orch = ConcileOrchestrator(event_log=EventLog(sys.argv[1]), codex=Driver())
orch.send_message(room_id=sys.argv[2], prompt="@codex /goal " + objective, client_request_id="submitted", wait_seconds=10)
"""
    assert subprocess.run([sys.executable, "-c", child, str(db), rid, case], cwd=Path(__file__).resolve().parents[1],
                          timeout=15).returncode == 37
    log = EventLog(db)
    release = threading.Event()
    observed = threading.Event()
    detached = threading.Event()
    expected_objective = "x " * 9000 + "goal" if case == "long_objective" else "sample"

    class Observer:
        supports_daemon_reattach = True

        def daemon_identity(self):
            return "daemon-B" if case == "wrong_daemon" else "daemon-A"

        def read_thread(self, thread_id, include_turns=True):
            if case in ("child_turn", "foreign_child", "failed_child"):
                return {"thread": {"id": thread_id, "turns": [
                    {"id": "turn-A", "status": "completed"},
                    {"id": "turn-B", "rootTurnId": "unrelated" if case == "foreign_child" else "turn-A",
                     "status": "failed" if case == "failed_child" else "inProgress"},
                ]}}
            return {"thread": {"id": thread_id, "turns": [
                {"id": "foreign" if case == "wrong_turn" else "turn-A", "status": "inProgress"},
            ]}}

        def get_goal(self, thread_id):
            return {"goal": {"threadId": thread_id, "objective": expected_objective, "status": "active"}}

        def attach_turn(self, thread_id, turn_id, *, daemon_identity, objective, goal_created_at, on_server_request):
            self.callback = on_server_request
            assert goal_created_at == 1710000000
            assert (thread_id, turn_id, daemon_identity, objective) == ("thread-A", "turn-A", "daemon-A", expected_objective)
            return "turn-B" if case == "child_turn" else "turn-A"

        def detach_turn(self, tid):
            assert tid == "thread-A"
            detached.set()

        def register_active_turn(self, **kw):
            assert kw["thread_id"] == "thread-A" and kw["turn_id"] == ("turn-B" if case == "child_turn" else "turn-A")

        def unregister_active_turn(self, **kw):
            pass

        def observe_attached_turn(self, thread_id, turn_id, **kwargs):
            observed.set()
            assert kwargs["objective"] == expected_objective
            assert release.wait(5)
            if case == "disconnect":
                raise OSError("fixture disconnected")
            return {"thread_id": thread_id, "turn_id": turn_id, "turn_status": "completed",
                    "goal_status": "complete", "response": "Observed result", "goal_tokens": 13}

    orch = ConcileOrchestrator(event_log=log, codex=Observer())
    qty = lambda: len(orch.ledger.list_leases(room_id=rid))
    try:
        goal, = orch.ledger.list_open_goals(room_id=rid)
        before = orch.ledger.latest_attempt(goal["goal_id"])
        assert len(before["external_effects"]["daemon_lease_keys"]) == 3
        run_id = before["run_id"]
        if case == "foreign_owner":
            with log._write() as conn:
                conn.execute("UPDATE seat_leases SET owner_pid=? WHERE lease_key LIKE 'session:%'", (os.getpid(),))
        request = {"kind": "approval", "provider": "codex", "thread_id": "thread-A",
                   "turn_id": "turn-A", "method": "item/commandExecution/requestApproval", "provider_request_id": "1"}
        if case == "waiting":
            old = orch.ledger.create_interaction(room_id=rid, goal_id=goal["goal_id"], run_id=run_id,
                    seat_handle="codex", kind="approval", scope={}, payload=request,
                    external_turn_id="turn-A", provider_request_id="1")
            orch.ledger.transition_goal(goal["goal_id"], status="waiting_approval")
            orch.ledger.cancel_interactive_interactions()  # Worker startup cancels interactions whose waiter died.
        if case == "terminal_receipt":
            orch.ledger.update_request("submitted", scope_room_id=rid, status="failed", result={"original": True})
        result = orch.reconcile_goals(rid)
        accepted = case not in ("foreign_owner", "wrong_turn", "wrong_daemon", "foreign_child", "failed_child")
        assert result["reconciled"][0]["stage"] == (2 if accepted else 4)
        if not accepted:
            assert not observed.is_set() and qty() == 3
            assert orch.ledger.get_goal(goal["goal_id"])["status"] == "needs_reconcile"
            return
        assert observed.wait(2)
        assert orch.reconcile_goals(rid)["reconciled"] == []
        assert log.get_run(run_id)["status"] == "running" and qty() == 3
        assert all(lease["owner_pid"] == os.getpid() and lease["generation"] >= 2
                   for lease in orch.ledger.list_leases(room_id=rid))
        if case == "completed":
            # Another process started its probe before this observer won the claim.
            peer_log = EventLog(db)
            try:
                peer_ledger = ExecutionLedger(peer_log)
                for stale in (goal, peer_ledger.get_goal(goal["goal_id"])):
                    assert peer_ledger.record_orphan_observation(
                        stale, before, status="needs_reconcile", report={"stage": 4}, anchor={}) is None
                assert peer_ledger.latest_attempt(goal["goal_id"])["status"] == "running"
            finally:
                peer_log.close()
        if case == "waiting":
            assert orch.codex.callback(request)["decision"] == "deny"
            assert orch.ledger.get_interaction(old["interaction_id"])["status"] == "cancelled"
            answers = []
            ask = threading.Thread(target=lambda: answers.append(orch.codex.callback(dict(request, provider_request_id="2"))))
            ask.start()
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and not orch.ledger.list_pending_interactions(rid):
                time.sleep(0.01)
            fresh, = orch.ledger.list_pending_interactions(rid)
            orch.resolve_interaction(rid, fresh["interaction_id"], decision="approve", seat_handle="codex",
                                     expected_provider_request_id="2")
            ask.join(timeout=2)
            assert answers and answers[0]["decision"] == "approve"
        if case == "policy_drift":
            cfg = [dict(c, enabled=False) for c in room["seat_configs"]]
            log.ensure_room(room_id=rid, seat_configs=cfg)
            assert orch.codex.callback(request)["decision"] == "deny"
            assert not orch.ledger.list_pending_interactions(rid)
        if case == "lost_fence":
            with log._write() as conn:
                conn.execute("UPDATE seat_leases SET generation=generation+1 WHERE lease_key LIKE 'workspace:%'")
        if case in ("terminal_goal", "terminal_conflict"):
            sealed = orch.ledger.transition_goal(goal["goal_id"],
                status="cancelled" if case == "terminal_conflict" else "completed", used_tokens_delta=4)
        peer = log.append_event(rid, author_seat="user", kind="question", content="An undelivered follow-up")
        release.set()
        run = _wait_run_done(log, run_id)
        receipt = orch.ledger.get_request("submitted", scope_room_id=rid)
        after = orch.ledger.latest_attempt(goal["goal_id"])
        assert (after["attempt_id"], after["run_id"]) == (before["attempt_id"], run_id)
        assert detached.wait(2)
        if case in ("terminal_goal", "terminal_conflict"):
            assert orch.ledger.get_goal(goal["goal_id"]) == sealed
        if case == "terminal_conflict":
            assert (run["status"], after["status"], receipt["status"], qty()) == ("error", "interrupted", "failed", 0)
        elif case not in ("lost_fence", "disconnect"):
            assert (run["status"], after["status"]) == ("completed",) * 2
            if case == "terminal_receipt":
                assert receipt["status"] == "failed" and receipt["result"] == {"original": True}
            else:
                assert receipt["status"] == "completed"
            assert orch.ledger.get_goal(goal["goal_id"])["status"] == "completed"
            assert qty() == 0 and after["tokens_delta"] == (9 if case == "terminal_goal" else 13)
            proposal, = [ev for ev in log.list_events(rid) if ev["content"] == "Observed result"]
            assert run["seat_states"]["codex"]["event_id"] == proposal["event_id"]
            session = log.get_seat_session(rid, "codex")
            assert session["last_projected_seq"] < peer["seq"]
            assert proposal["seq"] in session["delivered_seqs"] and peer["seq"] not in session["delivered_seqs"]
        else:
            assert (run["status"], after["status"], receipt["status"]) == ("error", "outcome_unknown", "outcome_unknown")
            assert orch.ledger.get_goal(goal["goal_id"])["status"] == "needs_reconcile"
            assert qty() == 3
    finally:
        release.set()
        orch.close()
        log.close()


@pytest.mark.parametrize("case", ["v2", "legacy", "paged_error", "repeat_cursor", "duplicate", "wrong_thread",
                                  "missing_id", "missing_anchor", "inconsistent", "truncated"])
def test_codex_recovery_probes_complete_bounded_turn_history(tmp_path, case):
    root = {"id": "root", "status": "completed"}
    child = {"id": "child", "rootTurnId": "root", "status": "inProgress"}
    calls = []

    class History:
        def read_thread(self, tid, *, include_turns):
            embedded = [{"id": "another", "status": "completed"}] if case == "inconsistent" else []
            return {"thread": {"id": tid, "turns": embedded}}

        def list_turns(self, tid, *, cursor=None):
            calls.append(cursor)
            if case == "legacy":
                return {"turns": [root, child]}
            if case == "missing_anchor":
                return {"data": [dict(root, id="unrelated")]}
            if case == "wrong_thread":
                return {"threadId": "other", "data": []}
            if case == "truncated":
                return {"data": [{"id": str(len(calls)), "status": "completed"}], "nextCursor": str(len(calls))}
            if cursor is None:
                return {"data": [child], "nextCursor": "page2"}
            if case == "paged_error":
                raise OSError("unavailable")
            if case == "repeat_cursor":
                return {"data": [root], "nextCursor": "page2"}
            return {"data": [{"status": "completed"} if case == "missing_id" else (child if case == "duplicate" else root)]}

        def get_goal(self, tid):
            return {"goal": {"threadId": tid, "status": "active"}}

    log = EventLog(tmp_path / "probe.db")
    orch = ConcileOrchestrator(event_log=log, codex=History())
    try:
        probe = orch._probe_codex_readonly("thread", {"external_turn_id": "root"})
        if case in ("v2", "legacy"):
            assert probe["turns_observed"] and not probe["error"]
            assert probe["turns"] == [root, child] and probe["active_turn_id"] == "child"
        else:
            assert probe["error"] and not probe["turns_observed"] and not probe["active_turn_id"]
            assert not orch._prior_turn_stopped(probe, {})
        assert 1 <= len(calls) <= 32
    finally:
        orch.close()
        log.close()
