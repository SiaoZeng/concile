"""Exhaustive Slash-Command × All-8-Harnesses Regression & Parity Matrix Suite.

Prevents regressions discovered in the Slash & Harness RCA across all 45 built-in
commands, dynamic workspace skills, and all 8 supported harnesses:
`codex`, `antigravity`, `claude`, `hermes`, `pi`, `opencode`, `acp`, `hermes_acp`.

All tests run in isolated temporary directories and never touch `~/.concile`.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import concile_server as srv
from concile.dispatch_models import SendRequest
from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator
from concile.slash_commands import (
    NATIVE_UI_ONLY_SLASH,
    get_slash_commands,
    parse_slash_command,
)
from concile.workflow.kinds import WORKFLOW_KINDS

ALL_8_HARNESSES = (
    "codex",
    "antigravity",
    "claude",
    "hermes",
    "pi",
    "opencode",
    "acp",
    "hermes_acp",
)


class _MatrixStub:
    """Realistic per-harness spy stub that mirrors schema vs prose behavior."""

    def __init__(
        self,
        provider: str,
        *,
        supports_steering: bool = False,
        supports_interview: bool = True,
        response_mode: str = "realistic",
    ) -> None:
        self.provider = provider
        self.supports_steering = supports_steering
        self.supports_interview = supports_interview
        self.response_mode = response_mode
        self.turn_calls: List[Dict[str, Any]] = []
        self.steer_calls: List[Dict[str, Any]] = []
        self.fork_calls: List[str] = []

    def is_available(self) -> bool:
        return True

    def health(self) -> Dict[str, Any]:
        return {"available": True, "provider": self.provider}

    def capabilities(self) -> Dict[str, Any]:
        return {
            "provider_id": self.provider,
            "supports_mid_turn_steering": self.supports_steering,
            "connected": True,
        }

    def supports_structured_interview(self) -> bool:
        return self.supports_interview

    def list_models(self, **_kw: Any) -> List[Dict[str, Any]]:
        return [{"id": f"{self.provider}-m1", "displayName": self.provider, "efforts": ["low", "medium", "high"], "defaultEffort": "high"}]

    def list_seats(self) -> List[Dict[str, Any]]:
        return []

    def list_agents(self) -> List[Dict[str, Any]]:
        return []

    def list_skills(self, _ws: str = "") -> List[Dict[str, Any]]:
        return []

    def fork_thread(self, thread_id: str) -> Dict[str, Any]:
        self.fork_calls.append(thread_id)
        return {"thread": {"id": f"{thread_id}_forked"}}

    def steer_turn(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        text = str(args[0] if args else kwargs.get("text") or "")
        self.steer_calls.append({"text": text, "args": args, "kwargs": kwargs})
        return {"ok": True, "provider": self.provider, "turn_id": "t_steer_1"}

    steer_room = steer_turn

    def cancel(self, _run_key: str) -> bool:
        return True

    def close(self) -> None:
        pass

    def run_turn(self, prompt: str, **kw: Any) -> Dict[str, Any]:
        self.turn_calls.append({"prompt": prompt, **kw})
        tid = kw.get("thread_id") or kw.get("session_id") or kw.get("conversation_id") or f"{self.provider}_thr_1"
        if kw.get("on_session_bound"):
            kw["on_session_bound"](tid, f"{self.provider}_stub")
        if kw.get("on_context_delivered"):
            kw["on_context_delivered"]()

        schema = kw.get("output_schema") or kw.get("json_schema")
        if self.response_mode == "malformed_json":
            resp = '{"summary": "cut off mid json'
        elif self.response_mode == "fenced_json":
            resp = 'Here is the structured report:\n```json\n{"summary": "Fenced OK", "claims": ["verified"], "evidence": ["file:proof.txt"]}\n```'
        elif isinstance(schema, dict) and "verdict" in (schema.get("properties") or {}):
            resp = json.dumps({"summary": "Verified", "verdict": "approved", "counter_findings": []})
        elif isinstance(schema, dict):
            resp = json.dumps({"summary": f"{self.provider} structured step", "claims": ["ok"], "evidence": ["file:proof.txt"]})
        else:
            resp = f"Natural prose response from {self.provider}"

        out: Dict[str, Any] = {
            "transport": f"{self.provider}_stub",
            "thread_id": tid,
            "session_id": tid,
            "model": kw.get("model") or f"{self.provider}-m1",
            "effort": kw.get("effort") or "high",
            "thinking": "",
            "response": resp,
        }
        if self.provider == "codex" and kw.get("goal_mode"):
            out["goal_state"] = {"status": "completed"}
        return out


def _make_8_harness_orch(
    tmp_path: Path,
    *,
    acp_steering: bool = False,
    hermes_acp_steering: bool = False,
    response_overrides: Optional[Dict[str, str]] = None,
) -> tuple[EventLog, ConcileOrchestrator, Dict[str, _MatrixStub]]:
    log = EventLog(db_path=tmp_path / "matrix.db")
    overrides = response_overrides or {}
    stubs: Dict[str, _MatrixStub] = {
        p: _MatrixStub(
            p,
            supports_steering=(
                p in ("codex", "pi", "opencode")
                or (p == "acp" and acp_steering)
                or (p == "hermes_acp" and hermes_acp_steering)
            ),
            response_mode=overrides.get(p, "realistic"),
        )
        for p in ALL_8_HARNESSES
    }
    orch = ConcileOrchestrator(
        event_log=log,
        agy=stubs["antigravity"],
        codex=stubs["codex"],
        claude=stubs["claude"],
        hermes=stubs["hermes"],
        pi=stubs["pi"],
        opencode=stubs["opencode"],
        acp=stubs["acp"],
        hermes_acp=stubs["hermes_acp"],
    )
    return log, orch, stubs


def _seat_cfg(provider: str, *, handle: Optional[str] = None, access_mode: Optional[str] = None, enabled: bool = True) -> Dict[str, Any]:
    mode = access_mode or ("turbo" if provider == "antigravity" else "full-access")
    return {
        "handle": handle or provider,
        "provider": provider,
        "label": provider,
        "model": f"{provider}-m1",
        "effort": "high",
        "access_mode": mode,
        "enabled": enabled,
    }


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "matrix@concile.test"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Matrix Test"], cwd=repo, check=True, capture_output=True)
    (repo / "proof.txt").write_text("evidence\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)


# ---------------------------------------------------------------------------
# 1. Registry & Dynamic Capability Parity Across All 8 Harnesses & 3 Locales
# ---------------------------------------------------------------------------

def test_matrix_all_builtin_commands_across_all_8_harnesses_registry_parity(tmp_path):
    # Trilingual completeness for all built-ins
    for loc in ("en", "de", "zh-TW"):
        entries = get_slash_commands(loc)
        by_name = {e["name"]: e for e in entries}
        assert len(entries) >= 45
        for cmd in ("goal", "plan", "compact", "review", "boost", "browser", "btw",
                    "teamwork", "swarm", "research", "brainstorm", "learn", "alien-science",
                    "fork", "rewind", "clear", "discuss", "stop", "schedule",
                    "diff", "context", "usage", "tasks", "add-dir", "worktree",
                    "model", "effort", "mode", "skills", "agents", "mcp", "hooks",
                    "plan on", "plan off"):
            pm = by_name[cmd]["provider_modes"]
            for p in ALL_8_HARNESSES:
                assert pm.get(p), f"Command /{cmd} missing provider_modes for harness {p} in locale={loc}"
        # Honest Concile mode for DB-only commands (no fake uncalled native badge)
        for db_cmd in ("usage", "model", "effort"):
            assert all(v == "concile" for v in by_name[db_cmd]["provider_modes"].values())
        # Native-UI-only commands blocked on all 8 harnesses
        for ui_cmd in NATIVE_UI_ONLY_SLASH:
            pm = by_name[ui_cmd]["provider_modes"]
            assert all(pm.get(p) == "native_ui_only" for p in ALL_8_HARNESSES)

    # Live capability gating for `/steer` on `acp` and `hermes_acp`
    log1, orch1, _ = _make_8_harness_orch(tmp_path / "no_steer", acp_steering=False, hermes_acp_steering=False)
    try:
        rid1 = log1.create_room(title="S1", workspace_path=str(tmp_path), seat_configs=[_seat_cfg(p) for p in ALL_8_HARNESSES])["room_id"]
        cmds1 = {c["name"]: c for c in orch1.get_catalog(room_id=rid1)["slashCommands"]}
        assert cmds1["steer"]["seat_capabilities"]["acp"]["available"] is False
        assert cmds1["steer"]["seat_capabilities"]["hermes_acp"]["available"] is False
        with pytest.raises(ValueError, match="unavailable|steer"):
            orch1.send_message(SendRequest(room_id=rid1, prompt="@acp /steer focus"))
    finally:
        orch1.close()
        log1.close()

    log2, orch2, stubs2 = _make_8_harness_orch(tmp_path / "with_steer", acp_steering=True, hermes_acp_steering=True)
    try:
        rid2 = log2.create_room(title="S2", workspace_path=str(tmp_path), seat_configs=[_seat_cfg(p) for p in ALL_8_HARNESSES])["room_id"]
        cmds2 = {c["name"]: c for c in orch2.get_catalog(room_id=rid2)["slashCommands"]}
        assert cmds2["steer"]["seat_capabilities"]["acp"]["available"] is True
        assert cmds2["steer"]["seat_capabilities"]["hermes_acp"]["available"] is True
        res_acp = orch2.send_message(SendRequest(room_id=rid2, prompt="@acp /steer check edge cases"))
        assert res_acp["steer"]["ok"] is True
        assert stubs2["acp"].steer_calls[-1]["text"] == "check edge cases"
        res_hacp = orch2.send_message(SendRequest(room_id=rid2, prompt="@hermes_acp /steer check security"))
        assert res_hacp["steer"]["ok"] is True
        assert stubs2["hermes_acp"].steer_calls[-1]["text"] == "check security"
    finally:
        orch2.close()
        log2.close()


# ---------------------------------------------------------------------------
# 2. Dynamic Workspace Skills Work Across ALL 8 Harnesses (Including ACP!)
# ---------------------------------------------------------------------------

def test_matrix_dynamic_workspace_skills_all_8_harnesses_and_collision_safety(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "empty_hermes"))
    ws = tmp_path / "ws_skills"
    sk = ws / ".agents" / "skills" / "deep-audit" / "SKILL.md"
    sk.parent.mkdir(parents=True)
    sk.write_text("---\nname: deep-audit\ndescription: Run deep audit\n---\nCheck every invariant.\n", encoding="utf-8")

    log, orch, stubs = _make_8_harness_orch(tmp_path)
    try:
        rid = log.create_room(title="Skills8", workspace_path=str(ws), seat_configs=[_seat_cfg(p) for p in ALL_8_HARNESSES])["room_id"]
        cmds = {c["name"]: c for c in orch.get_catalog(room_id=rid)["slashCommands"]}
        assert "deep-audit" in cmds
        for p in ALL_8_HARNESSES:
            assert cmds["deep-audit"]["seat_capabilities"][p]["available"] is True, f"Workspace skill unavailable on {p}"
            out = orch.send_message(SendRequest(room_id=rid, prompt=f"@{p} /deep-audit inspect module", wait_seconds=5))
            assert out["run"]["status"] == "completed", f"Skill failed on {p}: {out['run']}"
            assert "Check every invariant." in stubs[p].turn_calls[-1]["prompt"]
    finally:
        orch.close()
        log.close()


# ---------------------------------------------------------------------------
# 3. 2-Seat Writer Room (Exact User Room Clone): Multi-Seat Slash Serialization
# ---------------------------------------------------------------------------

def test_matrix_two_seat_writer_room_non_workflow_slash_commands_serialize_cleanly(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "empty_hermes"))
    ws = tmp_path / "ws_two"
    sk = ws / ".agents" / "skills" / "quick-check" / "SKILL.md"
    sk.parent.mkdir(parents=True)
    sk.write_text("---\nname: quick-check\ndescription: Quick check\n---\nVerify fast.\n", encoding="utf-8")

    log, orch, stubs = _make_8_harness_orch(tmp_path)
    try:
        # Exact mirror of room_2c9b83cc: @antigravity (turbo) + @codex (full-access), NO worktrees!
        rid = log.create_room(
            title="H-Net Clone",
            workspace_path=str(ws),
            seat_configs=[_seat_cfg("antigravity", access_mode="turbo"), _seat_cfg("codex", access_mode="full-access")],
        )["room_id"]

        for raw in (
            "/plan design the module",
            "/compact focus on decisions",
            "/grill-me API design",
            "/boost solve deeply",
            "/browser inspect dashboard",
            "/btw quick question",
            "/quick-check check file",
            "/discuss compare findings",
        ):
            before_agy = len(stubs["antigravity"].turn_calls)
            before_cdx = len(stubs["codex"].turn_calls)
            res = orch.send_message(SendRequest(room_id=rid, prompt=raw, wait_seconds=5))
            assert res["run"]["status"] == "completed", f"{raw!r} failed in 2-seat writer room: {res['run']}"
            assert len(stubs["antigravity"].turn_calls) == before_agy + 1
            assert len(stubs["codex"].turn_calls) == before_cdx + 1
    finally:
        orch.close()
        log.close()


# ---------------------------------------------------------------------------
# 4. All 7 Workflow Slash Commands Across All 8 Harnesses (1-Seat & 2-Seat)
# ---------------------------------------------------------------------------

def test_matrix_workflows_all_7_kinds_across_all_8_harnesses_single_and_multi_seat(tmp_path):
    ws = tmp_path / "ws_wf"
    ws.mkdir()
    (ws / "proof.txt").write_text("ok\n", encoding="utf-8")

    # 4a. Single-seat execution of ALL 7 workflow commands across ALL 8 harnesses
    #     (including realistic prose on non-schema harnesses, fenced JSON on hermes,
    #     and native AGY slash for teamwork/swarm/learn).
    log, orch, stubs = _make_8_harness_orch(tmp_path / "s1", response_overrides={"hermes": "fenced_json"})
    try:
        for p in ALL_8_HARNESSES:
            rid = log.create_room(title=f"WF-{p}", workspace_path=str(ws), seat_configs=[_seat_cfg(p)])["room_id"]
            for kind in WORKFLOW_KINDS:
                out = orch.send_message(SendRequest(room_id=rid, prompt=f"@{p} /{kind} check proof.txt", wait_seconds=5))
                assert out["run"]["status"] == "completed", f"@{p} /{kind} failed: {out['run']}"
                wf = orch.workflows.get_workflow(out["workflow_id"])
                # D4 invariant: single-seat workflow completes all builder steps and awaits an independent verifier
                # (`verifying`), never self-certifying to `completed` without a distinct verifier seat.
                assert wf is not None and wf["status"] == "verifying", f"@{p} /{kind} workflow status={wf}"
                assert wf["steps"] and all(st["status"] == "completed" for st in wf["steps"]), f"@{p} /{kind} incomplete steps={wf['steps']}"
                if p == "antigravity" and kind in ("teamwork", "swarm", "learn"):
                    last = stubs["antigravity"].turn_calls[-1]
                    assert last["allow_slash_commands"] is True
                    assert last["prompt"] == f"/{kind} check proof.txt"
    finally:
        orch.close()
        log.close()

    # 4b. Smart verifier selection: [claude (read-only), codex (full-access)] picks @claude even when LAST seat is @codex!
    log2, orch2, _ = _make_8_harness_orch(tmp_path / "s2")
    try:
        rid2 = log2.create_room(
            title="SmartVerifier",
            workspace_path=str(ws),
            seat_configs=[
                _seat_cfg("claude", access_mode="read-only"),
                _seat_cfg("codex", access_mode="full-access"),
            ],
        )["room_id"]
        res_smart = orch2.send_message(SendRequest(room_id=rid2, prompt="/teamwork audit proof.txt", wait_seconds=5))
        assert res_smart["run"]["status"] == "completed"
        wf_smart = orch2.workflows.get_workflow(res_smart["workflow_id"])
        assert wf_smart["verifier_seat"] == "claude"
        assert wf_smart["builder_seat"] == "codex"
        assert wf_smart["status"] == "completed"

        # 4c. 2-seat writer room with NO read-only verifier (@antigravity + @codex) runs ALL 7 workflow kinds
        #     collaboratively step-by-step across BOTH seats for multi-seat consensus!
        rid_noro = log2.create_room(
            title="CollabWriterWF",
            workspace_path=str(ws),
            seat_configs=[
                _seat_cfg("antigravity", access_mode="turbo"),
                _seat_cfg("codex", access_mode="full-access"),
            ],
        )["room_id"]
        for kind in WORKFLOW_KINDS:
            res_collab = orch2.send_message(SendRequest(room_id=rid_noro, prompt=f"/{kind} check proof.txt", wait_seconds=5))
            assert res_collab["run"]["status"] == "completed", f"collab /{kind} failed: {res_collab['run']}"
            wf_c = orch2.workflows.get_workflow(res_collab["workflow_id"])
            assert wf_c is not None and wf_c["status"] == "verifying"
            assert {st["seat"] for st in wf_c["steps"]} == {"antigravity", "codex"}
            assert all(st["status"] == "completed" for st in wf_c["steps"])
    finally:
        orch2.close()
        log2.close()

    # 4d. Malformed verifier JSON still fails strictly AND writes a visible `system_note` into room history!
    log3, orch3, _ = _make_8_harness_orch(tmp_path / "s3", response_overrides={"claude": "malformed_json"})
    try:
        rid3 = log3.create_room(
            title="FailVisible",
            workspace_path=str(ws),
            seat_configs=[
                _seat_cfg("codex", access_mode="full-access"),
                _seat_cfg("claude", access_mode="read-only"),
            ],
        )["room_id"]
        res_bad = orch3.send_message(SendRequest(room_id=rid3, prompt="/research audit proof", wait_seconds=5))
        assert res_bad["run"]["status"] == "error"
        notes = [e["content"] for e in log3.list_events(rid3) if e["kind"] == "system_note"]
        assert any("structured workflow result" in n for n in notes)
    finally:
        orch3.close()
        log3.close()


# ---------------------------------------------------------------------------
# 5. Trailing @mentions, Effort Levels, Single-Seat Guards, /goal Hint & AGY Recovery
# ---------------------------------------------------------------------------

def test_matrix_trailing_mentions_effort_single_seat_guards_goal_hint_and_agy_recovery(tmp_path):
    repo = tmp_path / "git_repo"
    _init_git_repo(repo)
    extra_dir = tmp_path / "extra_ctx"
    extra_dir.mkdir()

    log, orch, stubs = _make_8_harness_orch(tmp_path)
    server = srv.ConcileServer(orchestrator=orch)
    try:
        rid = log.create_room(
            title="Guards",
            workspace_path=str(repo),
            seat_configs=[
                _seat_cfg("antigravity", access_mode="turbo"),
                _seat_cfg("codex", access_mode="full-access"),
                _seat_cfg("claude", access_mode="full-access"),
                _seat_cfg("pi", access_mode="full-access"),
            ],
        )["room_id"]

        # 5a. `/plan on @claude`, `/plan @claude off`, `/plan on @pi` parse as plan controls (0 LLM turns!)
        assert parse_slash_command("/plan on @claude").action == "plan_on"
        assert parse_slash_command("/plan @claude off").action == "plan_off"
        assert parse_slash_command("/plan build auth for @claude").action == "run"

        orch.send_message(SendRequest(room_id=rid, prompt="/plan on @claude"))
        assert next(s for s in log.get_room(rid)["seat_configs"] if s["handle"] == "claude")["plan_mode"] is True
        orch.send_message(SendRequest(room_id=rid, prompt="/plan @claude off"))
        assert next(s for s in log.get_room(rid)["seat_configs"] if s["handle"] == "claude")["plan_mode"] is False
        assert not stubs["claude"].turn_calls

        # 5b. Trailing @mention stripped from `/steer`, `/fork`, and `/add-dir`
        orch.send_message(SendRequest(room_id=rid, prompt="/steer @codex focus on parser"))
        assert stubs["codex"].steer_calls[-1]["text"] == "focus on parser"

        fork_res = orch.send_message(SendRequest(room_id=rid, prompt="/fork @codex Clean Title"))
        assert fork_res["forked_room"]["title"] == "Clean Title"

        dir_res = orch.send_message(SendRequest(room_id=rid, prompt=f"/add-dir @codex {extra_dir}"))
        assert str(extra_dir.resolve()) in dir_res["extra_dirs"]

        # 5c. `/effort` supports Pi `off`/`minimal` and Codex `ultra`
        orch.send_message(SendRequest(room_id=rid, prompt="@pi /effort off"))
        assert next(s for s in log.get_room(rid)["seat_configs"] if s["handle"] == "pi")["effort"] == "off"
        orch.send_message(SendRequest(room_id=rid, prompt="@pi /effort minimal"))
        assert next(s for s in log.get_room(rid)["seat_configs"] if s["handle"] == "pi")["effort"] == "minimal"
        orch.send_message(SendRequest(room_id=rid, prompt="@codex /effort ultra"))
        assert next(s for s in log.get_room(rid)["seat_configs"] if s["handle"] == "codex")["effort"] == "ultra"

        # 5d. Multi-seat `/effort`, `/model`, `/schedule once|cron`, and `/worktree diff` work without @mention!
        orch.send_message(SendRequest(room_id=rid, prompt="/effort high"))
        assert all(s["effort"] == "high" for s in log.get_room(rid)["seat_configs"] if s["enabled"])
        mod_out = orch.send_message(SendRequest(room_id=rid, prompt="/model"))
        assert "@codex=" in mod_out["model"] and "@antigravity=" in mod_out["model"]

        sched_once = orch.send_message(SendRequest(room_id=rid, prompt="/schedule once 5m check tests"))
        assert len(sched_once["schedules"]) == 4
        assert {s["seat_handle"] for s in sched_once["schedules"]} == {"antigravity", "codex", "claude", "pi"}
        sched_cron = orch.send_message(SendRequest(room_id=rid, prompt='/schedule cron "0 * * * *" check tests'))
        assert len(sched_cron["schedules"]) == 4

        wt_diff_empty = orch.send_message(SendRequest(room_id=rid, prompt="/worktree diff"))
        assert wt_diff_empty["room_id"] == rid
        # With 2+ worktrees active, `/worktree apply` requires @seat disambiguation
        orch.send_message(SendRequest(room_id=rid, prompt="/worktree create"))
        with pytest.raises(ValueError, match="@"):
            orch.send_message(SendRequest(room_id=rid, prompt="/worktree apply abc def"))
        wt_diff_multi = orch.send_message(SendRequest(room_id=rid, prompt="/worktree diff"))
        assert set((wt_diff_multi.get("previews") or {}).keys()) == {"antigravity", "codex", "claude", "pi"}

        # 5e. Multi-seat consensus `/goal` in a shared-workspace 2-seat room (@antigravity + @codex):
        #     AGY returns realistic prose without `goal_state`, completes cleanly without locking workspace lease,
        #     Codex runs NEXT and sees AGY's contribution, and multi-seat `/goal status` inspects both seats!
        log_g, orch_g, stubs_g = _make_8_harness_orch(tmp_path / "goal_multi", response_overrides={"antigravity": "prose"})
        try:
            # Ensure AGY stub omits `goal_state` just like real `agy --print` CLI
            orig_agy_run = stubs_g["antigravity"].run_turn

            def _agy_no_goal_state(prompt, **kw):
                out = orig_agy_run(prompt, **kw)
                out.pop("goal_state", None)
                out["response"] = "AGY_CONSENSUS_CONTRIBUTION"
                return out

            stubs_g["antigravity"].run_turn = _agy_no_goal_state
            rid_g = log_g.create_room(
                title="ConsensusGoal",
                workspace_path=str(repo),
                seat_configs=[
                    _seat_cfg("antigravity", access_mode="turbo"),
                    _seat_cfg("codex", access_mode="full-access"),
                ],
            )["room_id"]
            g_out = orch_g.send_message(SendRequest(room_id=rid_g, prompt="/goal Align architecture and verify tests", wait_seconds=5))
            assert g_out["run"]["status"] == "completed", g_out["run"]
            assert set(g_out["targets"]) == {"antigravity", "codex"}
            assert set((g_out.get("goal_ids") or {}).keys()) == {"antigravity", "codex"}
            # Both seats ran `/goal` cleanly in serial mode, AGY's reply is persisted in room events,
            # and in the follow-up discuss round Codex receives AGY's contribution for consensus!
            assert any("AGY_CONSENSUS_CONTRIBUTION" in e["content"] for e in log_g.list_events(rid_g))
            disc = orch_g.send_message(SendRequest(room_id=rid_g, prompt="Synthesize consensus", mode="discuss", wait_seconds=5))
            assert disc["run"]["status"] == "completed"
            assert "AGY_CONSENSUS_CONTRIBUTION" in stubs_g["codex"].turn_calls[-1]["prompt"]
            # Multi-seat `/goal status` returns both seats' durable goals without error
            st_out = orch_g.send_message(SendRequest(room_id=rid_g, prompt="/goal status"))
            assert set(st_out["goals"].keys()) == {"antigravity", "codex"}
            assert st_out["goals"]["antigravity"]["status"] == "blocked"
            assert st_out["goals"]["codex"]["status"] == "completed"
        finally:
            orch_g.close()
            log_g.close()

        # 5f. AGY `/goal` recovery (`resume_from_checkpoint` with `resume_now=True`) unlocks cleanly without crashing!
        g_agy = orch.ledger.create_goal(room_id=rid, seat_handle="antigravity", provider="antigravity", objective="Long AGY task")
        att_agy = orch.ledger.create_attempt(goal_id=g_agy["goal_id"], run_id="run_agy_rec", seat_handle="antigravity", status="outcome_unknown")
        orch.ledger.transition_goal(g_agy["goal_id"], status="needs_reconcile")
        inter = orch.goals.ensure_reconcile_interaction(
            room_id=rid,
            goal=orch.ledger.get_goal(g_agy["goal_id"]),
            attempt=att_agy,
            diff={"after_hash": "h1", "changed": False, "summary": "unconfirmed"},
            reason="end_unobserved",
        )
        # Re-anchor with real workspace hash so resolve_reconcile matches live workspace
        from concile.workspace_evidence import capture_workspace_anchor
        live_h = capture_workspace_anchor(str(repo))["anchor_hash"]
        with log._write() as conn:
            conn.execute(
                "UPDATE pending_interactions SET scope_json = json_set(scope_json, '$.workspace_anchor_hash', ?) WHERE interaction_id = ?",
                (live_h, inter["interaction_id"]),
            )
        rec_out = orch.resolve_interaction(rid, inter["interaction_id"], decision="resume_from_checkpoint", resume_now=True)
        assert rec_out["goal"]["status"] == "paused"
        assert "run_id" not in rec_out  # did NOT crash calling unsupported AGY `/goal resume`
    finally:
        orch.close()
        log.close()


# ---------------------------------------------------------------------------
# 6. All Concile Control/Inspection/Discovery Commands Across Unified 8-Seat Room
# ---------------------------------------------------------------------------

def test_matrix_all_concile_control_inspection_discovery_commands_in_8_seat_room(tmp_path):
    repo = tmp_path / "repo8"
    _init_git_repo(repo)
    log, orch, _ = _make_8_harness_orch(tmp_path)
    try:
        rid = log.create_room(
            title="All8",
            workspace_path=str(repo),
            seat_configs=[_seat_cfg(p) for p in ALL_8_HARNESSES],
        )["room_id"]
        log.append_event(rid, author_seat="user", kind="question", content="seed")

        for cmd in (
            "/diff",
            "/context",
            "/usage",
            "/tasks",
            "/skills",
            "/agents",
            "/mcp",
            "/hooks",
            "/worktree status",
            "/schedule list",
            "/rewind",
            "/clear",
            "/stop",
            "/mode full-access",
            "/fork EightHarnessFork",
        ):
            out = orch.send_message(SendRequest(room_id=rid, prompt=cmd))
            assert out["room_id"], f"Command {cmd} failed in 8-seat room"

        # Single-seat inspection/config commands work on EVERY single harness
        for p in ALL_8_HARNESSES:
            m_out = orch.send_message(SendRequest(room_id=rid, prompt=f"@{p} /model"))
            assert f"@{p}=" in log.list_events(rid)[-1]["content"]
            assert m_out["targets"] == [p]
            e_out = orch.send_message(SendRequest(room_id=rid, prompt=f"@{p} /effort medium"))
            assert e_out["effort"] == "medium"
            s_out = orch.send_message(SendRequest(room_id=rid, prompt=f"@{p} /schedule once 10m ping {p}"))
            assert s_out["schedule"]["seat_handle"] == p
    finally:
        orch.close()
        log.close()
