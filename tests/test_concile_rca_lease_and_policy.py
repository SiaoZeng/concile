"""Regression tests for Toyota RCA fixes N-4 (workspace lease deadlock & symmetric fencing),
N-6 (verified AGY read-only + Turbo default), and N-7 (cross-room recovery UX & enriched errors).
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import concile_server
from concile.dispatch_models import SendRequest
from concile.agy_adapter import resolve_agy_access_policy
from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator
from concile.redaction import TurnExecutionError


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "test@concile.local"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Concile Test"], cwd=str(repo), check=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)


class _StubAdapter:
    def __init__(self, provider: str, *, mode: str = "ok") -> None:
        self.provider = provider
        self.mode = mode
        self.calls: List[Dict[str, Any]] = []

    def is_available(self) -> bool:
        return True

    def list_models(self, **_kw: Any) -> List[Dict[str, Any]]:
        return [{"id": f"{self.provider}-m", "displayName": self.provider, "efforts": ["medium", "high"], "defaultEffort": "medium"}]

    def list_seats(self) -> List[Dict[str, Any]]:
        return []

    def list_agents(self) -> List[Dict[str, Any]]:
        return []

    def list_skills(self, _ws: str = "") -> List[Dict[str, Any]]:
        return []

    def supports_structured_interview(self) -> bool:
        return False

    def cancel(self, _key: str) -> bool:
        return True

    def close(self) -> None:
        pass

    def run_turn(self, prompt: str, **kw: Any) -> Dict[str, Any]:
        self.calls.append({"prompt": prompt, **kw})
        tid = kw.get("thread_id") or kw.get("conversation_id") or f"{self.provider}_thr_1"
        if kw.get("on_session_bound"):
            kw["on_session_bound"](tid, f"{self.provider}_stub")
        if kw.get("on_mutating_send"):
            kw["on_mutating_send"]("turn/start")
        if kw.get("on_context_delivered"):
            kw["on_context_delivered"]()
        if self.mode == "usage_limit_after_edit":
            # The provider changed the workspace before it hit the usage limit: the effects are uncertain.
            (Path(kw["workspace_path"]) / "half_done.txt").write_text("partial edit\n", encoding="utf-8")
        if self.mode in ("usage_limit", "usage_limit_after_edit"):
            # Deterministic provider usage-limit terminal failure (`outcome_unknown=False`)
            raise TurnExecutionError(
                "You've hit your usage limit. Upgrade to Plus to continue using Codex, or try again at 3:44 PM.",
                thread_id=tid,
                terminal_status="error",
                outcome_unknown=False,
            )
        if self.mode == "crash_unknown":
            # Genuine transport drop / unknown outcome (`outcome_unknown=True`)
            raise TurnExecutionError(
                "Codex app-server pipe closed mid-turn",
                thread_id=tid,
                terminal_status="error",
                outcome_unknown=True,
            )
        if kw.get("on_goal_event"):
            kw["on_goal_event"]("turn/completed", {"status": "completed"})
        schema = kw.get("output_schema") or kw.get("json_schema")
        if isinstance(schema, dict) and "verdict" in (schema.get("properties") or {}):
            resp = json.dumps({"summary": "Verified", "verdict": "approved", "counter_findings": []})
        elif isinstance(schema, dict) or "Return JSON matching " in prompt:
            resp = json.dumps({"summary": f"{self.provider} step", "claims": ["ok"], "evidence": ["file:README.md"]})
        else:
            resp = f"{self.provider} ok"
        return {
            "response": resp,
            "thinking": "",
            "model": f"{self.provider}-m",
            "thread_id": tid,
            "conversation_id": tid,
            "transport": f"{self.provider}_stub",
            "goal_state": {"status": "completed"},
        }


def _rpc(srv: concile_server.ConcileServer, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    resp = srv.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
    return resp["result"]["structuredContent"]


def test_n4_terminal_usage_limit_goal_releases_workspace_lease_and_never_deadlocks_peers(tmp_path):
    """N-4: A deterministic provider usage-limit error on `/goal` (`outcome_unknown=False`) transitions
    the goal cleanly to `usage_limited`, releases workspace/seat/session leases, creates NO spurious
    recovery interaction, and NEVER blocks `@antigravity` or other rooms on the same workspace."""
    ws = tmp_path / "repo"
    _init_git_repo(ws)

    log = EventLog(db_path=tmp_path / "concile.db")
    codex = _StubAdapter("codex", mode="usage_limit")
    agy = _StubAdapter("antigravity", mode="ok")
    hermes = _StubAdapter("hermes", mode="ok")
    orch = ConcileOrchestrator(event_log=log, codex=codex, agy=agy, hermes=hermes)
    try:
        room1 = log.create_room(title="Overnight Goal Room", workspace_path=str(ws))
        room2 = log.create_room(title="Fresh Handover Room", workspace_path=str(ws))
        rid1, rid2 = room1["room_id"], room2["room_id"]

        res_goal = orch.send_message(SendRequest(room_id=rid1, prompt="@codex /goal build feature X", wait_seconds=5))
        assert res_goal["run"]["status"] == "error"
        assert res_goal["run"]["seat_states"]["codex"].get("outcome_unknown") is not True

        goals = orch.ledger.list_goals(rid1, include_all_open=True)
        assert len(goals) == 1
        assert goals[0]["status"] == "usage_limited"
        att = orch.ledger.latest_attempt(goals[0]["goal_id"])
        assert att is not None and att["status"] == "failed"

        # Zero pending recovery interactions in either room
        assert orch.ledger.list_pending_interactions(rid1) == []
        assert orch.get_snapshot(rid2)["workspace_recovery_interactions"] == []

        # Workspace lease MUST be released cleanly
        ws_key = "workspace:" + hashlib.sha256(os.fsencode(str(ws.resolve()))).hexdigest()
        ws_lease = orch.ledger.get_lease(ws_key)
        assert ws_lease is None or not ws_lease.get("owner_id")

        # Peer @antigravity in Room 1 AND fresh Room 2 on the same workspace both succeed immediately!
        r_agy_same = orch.send_message(SendRequest(room_id=rid1, prompt="@antigravity verify state", wait_seconds=5))
        assert r_agy_same["run"]["status"] == "completed"
        r_agy_new = orch.send_message(SendRequest(room_id=rid2, prompt="@antigravity continue handover", wait_seconds=5))
        assert r_agy_new["run"]["status"] == "completed"

        # Once quota resets, `/goal resume` on @codex resumes the `usage_limited` goal cleanly.
        codex.mode = "ok"
        r_resume = orch.send_message(SendRequest(room_id=rid1, prompt="@codex /goal resume", wait_seconds=5))
        assert r_resume["run"]["status"] == "completed"
    finally:
        orch.close()
        log.close()


def test_usage_limit_after_a_workspace_change_needs_reconcile_and_is_no_usage_limit_for_the_autopilot(
        tmp_path, monkeypatch):
    """A usage limit that ends a `/goal` turn after the provider changed the workspace is no clean end: the goal
    needs reconciliation (leases held), and the seat result reports `outcome_unknown`, not `usage_limit`, so the
    Autopilot does not treat it as a quota stop."""
    from concile.turns.seat_turn import SeatTurn

    results: List[Dict[str, Any]] = []
    record = SeatTurn._record
    monkeypatch.setattr(SeatTurn, "_record", lambda self, result: (results.append(result), record(self, result))[1])
    ws = tmp_path / "repo"
    _init_git_repo(ws)
    log = EventLog(db_path=tmp_path / "concile.db")
    codex = _StubAdapter("codex", mode="usage_limit_after_edit")
    orch = ConcileOrchestrator(event_log=log, codex=codex, agy=_StubAdapter("antigravity"),
                               hermes=_StubAdapter("hermes"))
    try:
        rid = log.create_room(title="Goal Room", workspace_path=str(ws))["room_id"]
        res = orch.send_message(SendRequest(room_id=rid, prompt="@codex /goal build feature X", wait_seconds=5))
        assert res["run"]["status"] == "error"
        assert res["run"]["seat_states"]["codex"].get("outcome_unknown") is True
        goals = orch.ledger.list_goals(rid, include_all_open=True)
        assert len(goals) == 1 and goals[0]["status"] == "needs_reconcile"
        att = orch.ledger.latest_attempt(goals[0]["goal_id"])
        assert att is not None and att["status"] == "outcome_unknown"
        (seat_result,) = [r for r in results if r["handle"] == "codex"]
        assert seat_result["outcome_unknown"] is True
        assert (seat_result["failure_class"], seat_result["reset_at"]) == ("outcome_unknown", None)
    finally:
        orch.close()
        log.close()


def test_n4_and_n7_genuine_crash_blocks_single_and_parallel_symmetrically_and_surfaces_cross_room_recovery(tmp_path):
    """N-4 + N-7: A genuine `outcome_unknown` crash holds the workspace lease until recovery,
    blocks BOTH single-seat and parallel multi-seat writers symmetrically with an enriched readable error,
    surfaces `workspace_recovery_interactions` in another room on the same workspace (never unrelated repos),
    and unlocks cleanly when resolved."""
    ws = tmp_path / "repo_a"
    other_ws = tmp_path / "repo_b"
    _init_git_repo(ws)
    _init_git_repo(other_ws)

    log = EventLog(db_path=tmp_path / "concile.db")
    codex = _StubAdapter("codex", mode="crash_unknown")
    agy = _StubAdapter("antigravity", mode="ok")
    hermes = _StubAdapter("hermes", mode="ok")
    orch = ConcileOrchestrator(event_log=log, codex=codex, agy=agy, hermes=hermes)
    srv = concile_server.ConcileServer(orch)
    try:
        room1 = log.create_room(title="Broken Goal Room", workspace_path=str(ws))
        room2 = log.create_room(title="New Same-Repo Room", workspace_path=str(ws))
        room3 = log.create_room(title="Unrelated Repo Room", workspace_path=str(other_ws))
        rid1, rid2, rid3 = room1["room_id"], room2["room_id"], room3["room_id"]

        res_crash = orch.send_message(SendRequest(room_id=rid1, prompt="@codex /goal migrate db", wait_seconds=5))
        assert res_crash["run"]["status"] == "error"
        assert res_crash["run"]["seat_states"]["codex"].get("outcome_unknown") is True

        goals = orch.ledger.list_goals(rid1, include_all_open=True)
        assert len(goals) == 1 and goals[0]["status"] == "needs_reconcile"
        goal_id = goals[0]["goal_id"]

        # 0. Even BEFORE the 45s TTL expires (second 0), BOTH single-seat and parallel writers in Room 2
        #    surface the enriched awaiting-recovery error instead of a misleading "active run" conflict!
        r_pre_single = orch.send_message(SendRequest(room_id=rid2, prompt="@antigravity immediate check", wait_seconds=5))
        assert r_pre_single["run"]["status"] == "error"
        pre_s_err = r_pre_single["run"]["seat_states"]["antigravity"]["error"]
        assert "Broken Goal Room" in pre_s_err and goal_id in pre_s_err and "@codex" in pre_s_err
        r_pre_par = orch.send_message(SendRequest(room_id=rid2, prompt="immediate parallel check", explicit_targets=["antigravity", "hermes"], wait_seconds=5))
        assert r_pre_par["run"]["status"] == "error"
        for h in ("antigravity", "hermes"):
            pre_p_err = r_pre_par["run"]["seat_states"][h]["error"]
            assert "Broken Goal Room" in pre_p_err and goal_id in pre_p_err and "@codex" in pre_p_err

        # Force the held workspace lease to look expired (simulating >45s elapsed while waiting for recovery).
        ws_key = "workspace:" + hashlib.sha256(os.fsencode(str(ws.resolve()))).hexdigest()
        with log._write() as conn:
            conn.execute("UPDATE seat_leases SET expires_at = ? WHERE lease_key = ?", (time.time() - 10.0, ws_key))

        # 1. Single-seat writer in Room 2 fails closed with enriched human-readable context!
        r_single = orch.send_message(SendRequest(room_id=rid2, prompt="@antigravity edit something", wait_seconds=5))
        assert r_single["run"]["status"] == "error"
        single_err = r_single["run"]["seat_states"]["antigravity"]["error"]
        assert "workspace:" in single_err
        assert "Broken Goal Room" in single_err
        assert rid1 in single_err
        assert "@codex" in single_err
        assert goal_id in single_err

        # 2. Parallel shared writers in Room 2 ALSO fail closed symmetrically (no silent bypass)!
        r_parallel = orch.send_message(SendRequest(room_id=rid2, prompt="both agents please update files", explicit_targets=["antigravity", "hermes"], wait_seconds=5))
        assert r_parallel["run"]["status"] == "error"
        for h in ("antigravity", "hermes"):
            p_err = r_parallel["run"]["seat_states"][h]["error"]
            assert "workspace:" in p_err
            assert "Broken Goal Room" in p_err
            assert goal_id in p_err

        # 3. Cross-room snapshot in Room 2 surfaces `workspace_recovery_interactions` with source_room_title,
        #    keeps Room 2's `pending_interactions` strictly room-scoped, and does NOT leak to unrelated Room 3!
        snap2 = _rpc(srv, "concile_app_state", {"room_id": rid2})
        assert snap2["pending_interactions"] == []
        cross = snap2["workspace_recovery_interactions"]
        assert len(cross) == 1
        inter = cross[0]
        assert inter["room_id"] == rid1
        assert inter["goal_id"] == goal_id
        assert inter["kind"] == "reconcile_confirm"
        assert inter["payload"]["source_room_title"] == "Broken Goal Room"

        snap3 = _rpc(srv, "concile_app_state", {"room_id": rid3})
        assert snap3["workspace_recovery_interactions"] == []

        # 4. Resolving Room 1's interaction clears Room 2's cross-room banner and immediately unlocks Room 2!
        resolved = _rpc(srv, "concile_app_dispatch", {
            "action": "resolve_interaction",
            "room_id": inter["room_id"],
            "interaction_id": inter["interaction_id"],
            "decision": "discard_goal",
            "expected_goal_revision": inter["scope"]["goal_revision"],
            "expected_attempt_id": inter["scope"]["attempt_id"],
            "expected_workspace_anchor_hash": inter["scope"]["workspace_anchor_hash"],
        })
        assert "error" not in resolved
        snap2_after = _rpc(srv, "concile_app_state", {"room_id": rid2})
        assert snap2_after["workspace_recovery_interactions"] == []

        r_unlocked = orch.send_message(SendRequest(room_id=rid2, prompt="@antigravity now unlocked", wait_seconds=5))
        assert r_unlocked["run"]["status"] == "completed"
    finally:
        orch.close()
        log.close()


def test_n6_open_room_and_create_room_default_turbo_and_agy_read_only_unlocked(tmp_path):
    """N-6: Both `open_room` and `create_room` default to Turbo/Full-Access with 0 blocked seats;
    AGY `read-only` is verified & unblocked while `workspace-edit` remains blocked."""
    log = EventLog(db_path=tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log, agy=_StubAdapter("antigravity"), codex=_StubAdapter("codex"), hermes=_StubAdapter("hermes"))
    try:
        opened = orch.open_room(None, workspace=str(tmp_path))
        assert opened["default_access_mode"] == "full-access"
        by_seat = {s["handle"]: s for s in opened["seat_configs"]}
        assert by_seat["antigravity"]["access_mode"] == "turbo"
        assert by_seat["codex"]["access_mode"] == "full-access"
        assert by_seat["claude"]["access_mode"] == "full-access"
        assert by_seat["hermes"]["access_mode"] == "full-access"

        snap = orch.get_snapshot(opened["room_id"])
        assert all(not pol["blocked"] for pol in snap["effective_seat_policies"].values())

        ro_pol = resolve_agy_access_policy("read-only")
        assert ro_pol["blocked"] is False
        assert ro_pol["effective_access_mode"] == "read-only"
        assert ro_pol["blocks_file_writes"] is True
        assert ro_pol["blocks_shell"] is True
        assert ro_pol["blocks_mcp_mutations"] is True
        assert resolve_agy_access_policy("workspace-edit")["blocked"] is True

        # P1-2: Direct `log.create_room(default_access_mode="read-only")` aligns default seats too.
        ro_room = log.create_room(title="Direct RO", workspace_path=str(tmp_path), default_access_mode="read-only")
        assert ro_room["default_access_mode"] == "read-only"
        assert all(s["access_mode"] == "read-only" for s in ro_room["seat_configs"])
    finally:
        orch.close()
        log.close()


def test_p0_usage_limit_regex_no_false_positives_and_paused_goal_survives_workspace_contention(tmp_path):
    """P0-1 & P0-2 & P1-1 regressions from independent Drift/Break Audit:
    1. The text classification (`providers.failure.reads_as_usage_limit`) does NOT false-positive on line/port numbers (`1429`, `5429`, `_429`) or recursion limits.
    2. Resuming a `paused` goal in Room 2 while Room 1 holds the workspace lease preserves Room 2's goal as `paused`
       (never permanently killing it to terminal `failed`).
    3. Multi-seat workflow in a `read-only` room does NOT promote the only unblocked seat to `verifier_seat`
       and starve all workers."""
    from concile.providers.failure import reads_as_usage_limit

    # P0-1: No false positives, real provider usage limits still match.
    for false_pos in (
        "SyntaxError in concile/orchestrator_turns.py line 1429",
        "Permission denied: /tmp/work_429/out.txt",
        "Connection refused on 127.0.0.1:5429",
        "You hit your recursion limit",
    ):
        assert reads_as_usage_limit(false_pos) is False, false_pos
    for real_limit in (
        "You've hit your usage limit. Upgrade to Plus to continue using Codex, or try again at 3:44 PM.",
        "HTTP 429 Too Many Requests",
        "API error 429: rate limit exceeded",
        "Your credit balance is too low",
        "You hit your weekly limit",
    ):
        assert reads_as_usage_limit(real_limit) is True, real_limit

    ws = tmp_path / "repo_p0"
    _init_git_repo(ws)
    log = EventLog(db_path=tmp_path / "concile.db")
    codex = _StubAdapter("codex", mode="crash_unknown")
    agy = _StubAdapter("antigravity", mode="ok")
    claude = _StubAdapter("claude", mode="ok")
    hermes = _StubAdapter("hermes", mode="ok")
    orch = ConcileOrchestrator(event_log=log, codex=codex, agy=agy, claude=claude, hermes=hermes)
    try:
        r1 = log.create_room(title="Lock Holder", workspace_path=str(ws))
        r2 = log.create_room(title="Paused Resumer", workspace_path=str(ws))
        rid1, rid2 = r1["room_id"], r2["room_id"]

        # P0-2: Create a paused goal in Room 2, then lock workspace via Room 1 crash.
        paused_g = orch.ledger.create_goal(
            room_id=rid2, seat_handle="codex", provider="codex",
            objective="Preserve me across workspace contention", status="paused",
            expected_workspace=str(ws),
        )
        orch.send_message(SendRequest(room_id=rid1, prompt="@codex /goal hold workspace", wait_seconds=5))

        # Attempting `/goal resume` in Room 2 hits workspace lock contention; Room 2's goal MUST remain `paused`!
        codex.mode = "ok"
        res_contended = orch.send_message(SendRequest(room_id=rid2, prompt="@codex /goal resume", wait_seconds=5))
        assert res_contended["run"]["status"] == "error"
        refreshed = orch.ledger.get_goal(paused_g["goal_id"])
        assert refreshed is not None and refreshed["status"] == "paused", refreshed

        # P1-1: With both @claude and @antigravity in read-only, schema-enforced @claude MUST be preferred
        # as `verifier_seat` over @antigravity regardless of seat order!
        ro_room = log.create_room(
            title="RO Verifier Priority",
            workspace_path=str(ws),
            default_access_mode="read-only",
            seat_configs=[
                {"handle": "claude", "label": "Claude", "provider": "claude", "model": "opus", "effort": "medium", "access_mode": "read-only", "profile": "", "enabled": True},
                {"handle": "antigravity", "label": "AGY", "provider": "antigravity", "model": "gemini-4-neon", "effort": "medium", "access_mode": "read-only", "profile": "", "enabled": True},
            ],
        )
        res_wf = orch.send_message(SendRequest(room_id=ro_room["room_id"], prompt="/teamwork inspect README.md", wait_seconds=5))
        assert res_wf["run"]["status"] == "completed", res_wf["run"]
        wf = orch.workflows.get_workflow(res_wf["workflow_id"])
        assert wf is not None and wf["verifier_seat"] == "claude"
        assert wf["builder_seat"] == "antigravity"
    finally:
        orch.close()
        log.close()
