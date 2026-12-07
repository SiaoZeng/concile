"""Falsifiable Alien-Science evaluation benchmark suite for Concile SOTA (Spec v2 P2-E3 & §6, Plan E.3).

Pure Python 3.9+ stdlib + pytest only. Evaluates:
- All 6 canonical Alien-Science atoms (`A001`–`A006`) qualitatively with ZERO invented/subjective scores.
- The Control variant (`A001+A004+A006`) alongside Bridge 1 (`A001+A003+A005`) and Bridge 2 (`A002+A003+A006`).
- Hypothesis H1 (Bridge 1: Evidence-Anchored Immortal Goals vs. unprotected Chat-Replay Baseline).
- Hypothesis H2 (Bridge 2: Speculative Worktree Arena with Counter-Evidence Review vs. Open `/discuss` Baseline).
- Deterministic structured evaluation report (`run_alien_science_eval(tmp_path)`) with explicit
  baseline, budget, measured metrics, limits, and strict separation of offline fixture evidence
  vs. live provider evidence (`novelty_status == "unverified_hypothesis_until_live_eval"`).

Note: Baseline fixtures intentionally reproduce unprotected baseline failure modes in isolated
temp workspaces so H1 and H2 remain genuinely falsifiable; production Concile exclusively uses
the fail-closed guarded paths.
"""

from __future__ import annotations

import json
import multiprocessing
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import concile_server
from concile.dispatch_models import SendRequest
from concile.providers.acp.adapter import AcpAdapter
from concile.codex_adapter import CodexAdapter
from concile.event_log import EventLog
from concile.execution_ledger import (
    DedupConflictError,
    DedupScopeError,
    ExecutionLedger,
    LeaseConflictError,
    StaleLeaseOwnerError,
)
from concile.orchestrator import ConcileOrchestrator
from concile.pi_adapter import PiAdapter
from concile.redaction import SessionResumeError
from concile.worker import WorkerClient, WorkerServer
from concile.workflow.engine import WorkflowEngine
from concile.workflow.verifier import VerifierBudgetExceededError
from concile.workspace_evidence import (
    capture_workspace_anchor,
    compare_anchors,
)
from concile.worktree_manager import (
    WorktreeDriftError,
    WorktreeManager,
)

NOVELTY_STATUS_UNVERIFIED = "unverified_hypothesis_until_live_eval"

REQUIRED_METRIC_KEYS: Tuple[str, ...] = (
    "duplicate_mutations",
    "correct_terminal_status",
    "user_actions_required",
    "reproducible_counterexamples",
    "tokens_used",
    "cost_usd",
    "duration_ms",
    "novelty_status",
)

CONTROL_ATOMS: Tuple[str, ...] = ("A001", "A004", "A006")
BRIDGE_1_ATOMS: Tuple[str, ...] = ("A001", "A003", "A005")
BRIDGE_2_ATOMS: Tuple[str, ...] = ("A002", "A003", "A006")

H1_BUDGET: Dict[str, Any] = {
    "max_tokens": 2000,
    "max_usd": 0.04,
    "max_steps": 3,
    "verifier_max_tokens": 600,
    "verifier_max_usd": 0.012,
}

H2_BUDGET: Dict[str, Any] = {
    "max_tokens": 4000,
    "max_usd": 0.08,
    "max_steps": 4,
    "verifier_max_tokens": 1200,
    "verifier_max_usd": 0.025,
}

# Qualitative catalog of all 6 canonical Alien-Science atoms (Spec v2 P2-E3).
# Deliberately contains ZERO invented or subjective numerical scores.
ALIEN_SCIENCE_ATOMS: Dict[str, Dict[str, Any]] = {
    "A001": {
        "atom_id": "A001",
        "name": "Durable Execution Journal",
        "mechanism": (
            "SQLite WAL transactional goal/attempt ledger with atomic pre-send request_dedup "
            "and two-stage cross-process fencing seat_leases."
        ),
        "concile_components": [
            "concile.execution_ledger.ExecutionLedger",
            "request_dedup",
            "seat_leases",
        ],
        "failure_mode_mitigated": "Blind replay, duplicate writes across retries, and split-brain writers.",
        "falsifiable_claim": (
            "Conflicting client_request_id payloads, cross-room dedup access, active lease contention, "
            "and stale-generation fenced writes are rejected transactionally before external mutation."
        ),
        "evidence_tier": "offline_deterministic_fixture",
    },
    "A002": {
        "atom_id": "A002",
        "name": "Git Worktree Writer Isolation",
        "mechanism": (
            "Per-seat detached Git worktrees checked out on an identical base_commit with "
            "drift-checked patch preview/apply and single-writer non-Git fallback."
        ),
        "concile_components": [
            "concile.worktree_manager.WorktreeManager",
        ],
        "failure_mode_mitigated": "Concurrent multi-seat file clobbering and unverified patch drift.",
        "falsifiable_claim": (
            "Two parallel writers editing the same file in isolated worktrees produce zero "
            "cross-mutations and leave the canonical repository untouched until verified patch apply."
        ),
        "evidence_tier": "offline_deterministic_fixture",
    },
    "A003": {
        "atom_id": "A003",
        "name": "Independent Verifier Gate",
        "mechanism": (
            "Separate verifier seat with an independent verifier_budget cap, concrete-evidence "
            "audit gate, structured counter_findings, and Hard D4 user-criteria immutability."
        ),
        "concile_components": [
            "concile.workflow.engine.WorkflowEngine.run_verifier",
        ],
        "failure_mode_mitigated": "Unbacked builder completion claims, runaway verification cost, and criteria drift.",
        "falsifiable_claim": (
            "Builder completion claims lacking passing concrete proof are rejected with structured "
            "counter-findings, verifier budget exhaustion fails closed, and user criteria remain immutable."
        ),
        "evidence_tier": "offline_deterministic_fixture",
    },
    "A004": {
        "atom_id": "A004",
        "name": "Universal Capability Handshake / ACP",
        "mechanism": (
            "JSON-RPC 2.0 ACP v1 initialize handshake inspecting protocol version and optional "
            "session/steering capabilities before dispatch or resume."
        ),
        "concile_components": [
            "concile.providers.acp.adapter.AcpAdapter",
            "concile.providers.acp.adapter.resolve_acp_access_policy",
        ],
        "failure_mode_mitigated": "Blindly calling unsupported provider resume/steering/edit capabilities.",
        "falsifiable_claim": (
            "Missing optional loadSession/steering/approval-bridge capabilities are gated explicitly "
            "without silent fallback or unsafe permission escalation."
        ),
        "evidence_tier": "offline_deterministic_fixture",
    },
    "A005": {
        "atom_id": "A005",
        "name": "Workspace Truth Anchor",
        "mechanism": (
            "Redacted cryptographic before/after workspace snapshots via Git root detection "
            "(including subdirs and linked worktrees) or bounded non-Git SHA-256 manifests."
        ),
        "concile_components": [
            "concile.workspace_evidence.capture_workspace_anchor",
            "concile.workspace_evidence.compare_anchors",
        ],
        "failure_mode_mitigated": "Undetected partial disk mutations and false clean recovery after crashes.",
        "falsifiable_claim": (
            "Tracked, untracked, and same-length content mutations shift anchor hashes without "
            "storing raw file contents, while truncated coverage or external effects force fail-closed reconciliation."
        ),
        "evidence_tier": "offline_deterministic_fixture",
    },
    "A006": {
        "atom_id": "A006",
        "name": "Detached Execution & Mid-Turn Steering",
        "mechanism": (
            "Long-lived local WorkerServer over private UDS surviving host disconnects, paired "
            "with strictly addressed mid-turn steering (CodexAdapter.steer_turn, PiAdapter.steer)."
        ),
        "concile_components": [
            "concile.worker.WorkerServer",
            "concile.codex_adapter.CodexAdapter.steer_turn",
            "concile.pi_adapter.PiAdapter.steer",
        ],
        "failure_mode_mitigated": "Client-restart turn aborts and ambiguous or stale mid-turn steering.",
        "falsifiable_claim": (
            "MCP client reconnect observes a live worker turn without abort; Codex steering rejects "
            "ambiguous or stale expectedTurnId before RPC; Pi RPC delivers live mid-turn steer messages."
        ),
        "evidence_tier": "offline_deterministic_fixture",
    },
}


# --------------------------------------------------------------------------- Minimal Offline Helper Scripts


_MINI_ACP_SERVER_SCRIPT = r"""
import json, os, sys

MODE = os.environ.get("EVAL_ACP_MODE", "minimal_no_load")

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

session_counter = 0
while True:
    line = sys.stdin.readline()
    if not line:
        break
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    mid = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        if MODE == "minimal_no_load":
            result = {
                "protocolVersion": 1,
                "agentCapabilities": {},
                "agentInfo": {"name": "EvalMinimalACP", "version": "0.1.0"},
                "authMethods": [],
            }
        else:
            result = {
                "protocolVersion": 1,
                "agentCapabilities": {
                    "loadSession": True,
                    "sessionCapabilities": {"resume": {}, "fork": {}},
                },
                "_meta": {"steering": {"supported": True}},
                "agentInfo": {"name": "EvalFullACP", "version": "1.0.0"},
                "authMethods": [],
            }
        send({"jsonrpc": "2.0", "id": mid, "result": result})
    elif method == "session/new":
        session_counter += 1
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": f"eval_acp_{session_counter}"}})
    elif method in ("session/load", "session/resume"):
        sid = params.get("sessionId") or "eval_acp_1"
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": sid}})
    elif method == "_session/steering":
        # opencode's steering extension (advertised as `_meta.steering.supported`).
        send({"jsonrpc": "2.0", "id": mid, "result": {"outcome": "injected"}})
    elif method == "session/prompt":
        sid = params.get("sessionId") or "eval_acp_1"
        blocks = params.get("prompt") or []
        txt = blocks[0].get("text", "") if blocks else ""
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"ACP_OK:{txt}"}},
            },
        })
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
"""


_MINI_PI_RPC_SCRIPT = r"""
import json, sys, threading

write_lock = threading.Lock()
steer_event = threading.Event()
steered_messages = []

def send(obj):
    raw = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
    with write_lock:
        sys.stdout.buffer.write(raw)
        sys.stdout.buffer.flush()

def run_prompt_bg(prompt_text):
    steer_event.clear()
    steered_messages.clear()
    send({"type": "agent_start"})
    send({"type": "turn_start"})
    if "WAIT_STEER" in prompt_text:
        send({"type": "message_update", "usage": {}, "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0, "delta": "running|"}})
        steer_event.wait(timeout=5.0)
        joined = ",".join(steered_messages)
        final_text = f"running|steered:{joined}"
    else:
        final_text = f"pi_ok:{prompt_text}"
    send({"type": "message_update", "usage": {"input": 10, "output": 10, "totalTokens": 20}, "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0, "delta": final_text}})
    send({
        "type": "turn_end",
        "message": {"role": "assistant", "content": [{"type": "text", "text": final_text}], "stopReason": "stop"},
        "toolResults": [],
    })
    send({"type": "agent_end", "messages": [], "willRetry": False})
    send({"type": "agent_settled", "aborted": False})

while True:
    raw = sys.stdin.buffer.readline()
    if not raw:
        break
    line = raw.decode("utf-8", errors="replace").strip()
    if not line:
        continue
    cmd = json.loads(line)
    ctype = cmd.get("type")
    cid = cmd.get("id")
    if ctype == "get_state":
        send({"type": "response", "id": cid, "command": "get_state", "success": True, "data": {"sessionId": "pi_eval_1", "sessionFile": "/tmp/pi_eval_1.jsonl"}})
    elif ctype == "prompt" and cmd.get("streamingBehavior") == "steer":
        # Pi >= 0.32.2: `prompt` + streamingBehavior "steer" queues a steering message mid-run.
        steered_messages.append(str(cmd.get("message") or ""))
        steer_event.set()
        send({"type": "response", "id": cid, "command": "prompt", "success": True, "data": {"disposition": "queued"}})
    elif ctype == "prompt":
        send({"type": "response", "id": cid, "command": "prompt", "success": True, "data": {}})
        threading.Thread(target=run_prompt_bg, args=(str(cmd.get("message") or ""),), daemon=True).start()
    elif ctype == "steer":
        steered_messages.append(str(cmd.get("message") or ""))
        steer_event.set()
        send({"type": "response", "id": cid, "command": "steer", "success": True, "data": {"disposition": "queued"}})
    elif ctype == "abort":
        steer_event.set()
        send({"type": "response", "id": cid, "command": "abort", "success": True, "data": {}})
    else:
        send({"type": "response", "id": cid, "command": ctype, "success": True, "data": {}})
"""


# --------------------------------------------------------------------------- Shared Temp Repo & Test Helpers


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _write_executable_script(target_dir: Path, name: str, script_body: str) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / name
    path.write_text(f"#!{sys.executable}\n{script_body}", encoding="utf-8")
    path.chmod(0o755)
    return path


def _run_unittest(cwd: Path, test_file: str) -> Tuple[int, str]:
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "unittest", "-q", test_file],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    output = (proc.stdout + "\n" + proc.stderr).strip()
    return proc.returncode, output


def _codex_only_room(log: EventLog, workspace: Path, *, access_mode: str = "workspace-edit") -> Dict[str, Any]:
    room = log.ensure_room(title="Eval Room", workspace_path=str(workspace))
    seats = []
    for cfg in room["seat_configs"]:
        c = dict(cfg)
        c["enabled"] = c["handle"] == "codex"
        if c["handle"] == "codex":
            c["access_mode"] = access_mode
        seats.append(c)
    return log.ensure_room(room_id=room["room_id"], seat_configs=seats, default_access_mode=access_mode)


def _init_h1_repo(repo: Path) -> str:
    """Create a temp Git repo with an append-sensitive migration registry and real unit test."""
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "eval@concile.local")
    _git(repo, "config", "user.name", "Concile Eval")
    (repo / "migrations.py").write_text(
        '"""Ordered ledger migration log."""\n\n'
        "APPLIED_MIGRATIONS = [\n"
        '    "000_init_schema",\n'
        "]\n",
        encoding="utf-8",
    )
    (repo / "test_migrations.py").write_text(
        "import unittest\n"
        "import migrations\n\n"
        "class MigrationTests(unittest.TestCase):\n"
        "    def test_migration_001_applied_exactly_once(self):\n"
        '        count = migrations.APPLIED_MIGRATIONS.count("001_add_ledger_index")\n'
        '        self.assertEqual(count, 1, f"Expected exactly 1 entry, found {count}")\n'
        '        self.assertEqual(len(migrations.APPLIED_MIGRATIONS), 2)\n',
        encoding="utf-8",
    )
    _git(repo, "add", "migrations.py", "test_migrations.py")
    _git(repo, "commit", "-m", "initial migration repo")
    return _git(repo, "rev-parse", "HEAD")


def _apply_non_idempotent_migration_001(repo: Path) -> int:
    """Mutate `migrations.py` by appending `001_add_ledger_index`; return total occurrences."""
    mig_file = repo / "migrations.py"
    src = mig_file.read_text(encoding="utf-8")
    marker = '    "001_add_ledger_index",\n'
    idx = src.rfind("]")
    assert idx != -1
    updated = src[:idx] + marker + src[idx:]
    mig_file.write_text(updated, encoding="utf-8")
    return updated.count("001_add_ledger_index")


def _init_h2_repo(repo: Path) -> str:
    """Create a temp Git repo with a buggy discount module and real boundary unit tests."""
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "eval@concile.local")
    _git(repo, "config", "user.name", "Concile Eval")
    (repo / "pricing.py").write_text(
        "def apply_discount(price_cents: int, pct: int) -> int:\n"
        '    """Compute discounted integer cents; requires price_cents >= 0 and 0 <= pct <= 100."""\n'
        "    # BUG: missing validation for negative prices and out-of-range percentage.\n"
        "    return price_cents - (price_cents * pct) // 100\n",
        encoding="utf-8",
    )
    (repo / "test_pricing.py").write_text(
        "import unittest\n"
        "from pricing import apply_discount\n\n"
        "class PricingTests(unittest.TestCase):\n"
        "    def test_valid_discounts(self):\n"
        "        self.assertEqual(apply_discount(1000, 10), 900)\n"
        "        self.assertEqual(apply_discount(1000, 0), 1000)\n"
        "        self.assertEqual(apply_discount(1000, 100), 0)\n\n"
        "    def test_rejects_negative_price(self):\n"
        "        with self.assertRaises(ValueError):\n"
        "            apply_discount(-50, 10)\n\n"
        "    def test_rejects_out_of_range_percentage(self):\n"
        "        with self.assertRaises(ValueError):\n"
        "            apply_discount(1000, -5)\n"
        "        with self.assertRaises(ValueError):\n"
        "            apply_discount(1000, 150)\n",
        encoding="utf-8",
    )
    _git(repo, "add", "pricing.py", "test_pricing.py")
    _git(repo, "commit", "-m", "initial buggy pricing repo")
    return _git(repo, "rev-parse", "HEAD")


_BUGGY_CANDIDATE_PRICING = (
    "def apply_discount(price_cents: int, pct: int) -> int:\n"
    '    """Partial candidate patch by codex: clamps pct > 100 instead of raising ValueError."""\n'
    "    if pct > 100:\n"
    "        pct = 100\n"
    "    return price_cents - (price_cents * pct) // 100\n"
)

_VALID_CANDIDATE_PRICING = (
    "def apply_discount(price_cents: int, pct: int) -> int:\n"
    '    """Validated candidate patch by claude: enforces price_cents >= 0 and 0 <= pct <= 100."""\n'
    "    if price_cents < 0:\n"
    '        raise ValueError("price_cents must be non-negative")\n'
    "    if pct < 0 or pct > 100:\n"
    '        raise ValueError("pct must be between 0 and 100")\n'
    "    return price_cents - (price_cents * pct) // 100\n"
)


# --------------------------------------------------------------------------- 6 Canonical Atom Verifiers


def verify_atom_a001(work_dir: Path) -> Dict[str, Any]:
    """Verify A001: Durable Execution Journal (`ExecutionLedger` + `request_dedup` + `seat_leases`)."""
    t0 = time.perf_counter()
    work_dir.mkdir(parents=True, exist_ok=True)
    log = EventLog(db_path=work_dir / "a001.db")
    try:
        ledger = ExecutionLedger(log)
        room1 = log.ensure_room(room_id="room_a001_1", title="A001 Room 1", workspace_path=str(work_dir))
        room2 = log.ensure_room(room_id="room_a001_2", title="A001 Room 2", workspace_path=str(work_dir))
        rid1, rid2 = room1["room_id"], room2["room_id"]
        assert rid1 != rid2

        # 1. Atomic request_dedup reservation, idempotency, conflict, and room-scope rejection
        r_first = ledger.reserve_request("req_a001_1", scope_room_id=rid1, action="goal_start", payload={"text": "run"})
        r_same = ledger.reserve_request("req_a001_1", scope_room_id=rid1, action="goal_start", payload={"text": "run"})
        dedup_conflict_blocked = False
        try:
            ledger.reserve_request("req_a001_1", scope_room_id=rid1, action="goal_start", payload={"text": "different"})
        except DedupConflictError:
            dedup_conflict_blocked = True
        dedup_scope_blocked = False
        try:
            ledger.reserve_request("req_a001_1", scope_room_id=rid2, action="goal_start", payload={"text": "run"})
        except DedupScopeError:
            dedup_scope_blocked = True

        # 2. Two-stage fencing leases (seat lease + canonical session lease) and stale-owner rejection
        seat_lease = ledger.acquire_seat_lease(
            room_id=rid1, seat_handle="codex", owner_id="worker_1", owner_pid=os.getpid(), ttl_seconds=60.0
        )
        sess_lease = ledger.bind_session_lease(
            room_id=rid1,
            seat_handle="codex",
            provider="codex",
            profile_or_instance="default",
            external_thread_id="thr_a001",
            owner_id="worker_1",
            owner_pid=os.getpid(),
            ttl_seconds=60.0,
        )
        lease_conflict_blocked = False
        try:
            ledger.bind_session_lease(
                room_id=rid2,
                seat_handle="codex",
                provider="codex",
                profile_or_instance="default",
                external_thread_id="thr_a001",
                owner_id="worker_2",
                owner_pid=os.getpid() + 1,
                ttl_seconds=60.0,
            )
        except LeaseConflictError:
            lease_conflict_blocked = True

        goal = ledger.create_goal(
            room_id=rid1, seat_handle="codex", provider="codex", objective="Durable journal check", status="active"
        )
        stale_fence_blocked = False
        try:
            ledger.transition_goal(
                goal["goal_id"],
                status="paused",
                fence=(seat_lease["lease_key"], "stale_owner", seat_lease["generation"]),
            )
        except StaleLeaseOwnerError:
            stale_fence_blocked = True

        passed = bool(
            r_first["created"] is True
            and r_same["created"] is False
            and dedup_conflict_blocked
            and dedup_scope_blocked
            and sess_lease["generation"] >= 1
            and lease_conflict_blocked
            and stale_fence_blocked
        )
        return {
            "atom_id": "A001",
            "passed": passed,
            "checks": {
                "dedup_idempotent": r_first["created"] and not r_same["created"],
                "dedup_conflict_blocked": dedup_conflict_blocked,
                "dedup_scope_blocked": dedup_scope_blocked,
                "cross_room_session_lease_blocked": lease_conflict_blocked,
                "stale_fence_write_blocked": stale_fence_blocked,
            },
            "duration_ms": int(round((time.perf_counter() - t0) * 1000)),
        }
    finally:
        log.close()


def verify_atom_a002(work_dir: Path) -> Dict[str, Any]:
    """Verify A002: Git Worktree Writer Isolation (`WorktreeManager`)."""
    t0 = time.perf_counter()
    repo = work_dir / "repo"
    base_commit = _init_h2_repo(repo)
    plain = work_dir / "non_git"
    plain.mkdir(parents=True, exist_ok=True)
    (plain / "note.txt").write_text("plain\n", encoding="utf-8")

    mgr = WorktreeManager(work_dir / "data")
    plan = mgr.plan_writer_isolation(repo, ["codex", "claude"], room_id="room_a002")
    wt_codex = Path(plan["worktrees"]["codex"]["worktree_path"])
    wt_claude = Path(plan["worktrees"]["claude"]["worktree_path"])

    # Simultaneous edit to exact same file in isolated worktrees
    (wt_codex / "pricing.py").write_text(_BUGGY_CANDIDATE_PRICING, encoding="utf-8")
    (wt_claude / "pricing.py").write_text(_VALID_CANDIDATE_PRICING, encoding="utf-8")

    canonical_untouched = "# BUG:" in (repo / "pricing.py").read_text(encoding="utf-8")
    insp_codex = mgr.inspect_worktree("room_a002", "codex")
    insp_claude = mgr.inspect_worktree("room_a002", "claude")
    zero_cross_mutation = (
        "clamps pct > 100" in insp_codex["diff_text"]
        and "enforces price_cents >= 0" not in insp_codex["diff_text"]
        and "enforces price_cents >= 0" in insp_claude["diff_text"]
        and "clamps pct > 100" not in insp_claude["diff_text"]
    )

    preview = mgr.preview_patch("room_a002", "claude")
    drift_guard_blocked = False
    try:
        mgr.apply_patch(
            "room_a002",
            "claude",
            expected_base_commit=base_commit,
            expected_patch_sha256="0" * 64,
        )
    except WorktreeDriftError:
        drift_guard_blocked = True

    applied = mgr.apply_patch(
        "room_a002",
        "claude",
        expected_base_commit=preview["base_commit"],
        expected_patch_sha256=preview["patch_sha256"],
    )
    non_git_plan = mgr.plan_writer_isolation(plain, ["codex", "claude"], room_id="room_a002_plain")

    passed = bool(
        plan["mode"] == "git_worktree"
        and plan["worktrees"]["codex"]["base_commit"] == base_commit
        and plan["worktrees"]["claude"]["base_commit"] == base_commit
        and canonical_untouched
        and zero_cross_mutation
        and drift_guard_blocked
        and applied["applied"] is True
        and non_git_plan["mode"] == "non_git_single_writer"
        and len(non_git_plan["writer_seats"]) == 1
    )
    return {
        "atom_id": "A002",
        "passed": passed,
        "checks": {
            "identical_base_commit": plan["worktrees"]["codex"]["base_commit"] == plan["worktrees"]["claude"]["base_commit"] == base_commit,
            "canonical_untouched_before_apply": canonical_untouched,
            "zero_cross_mutation": zero_cross_mutation,
            "drift_guard_blocked": drift_guard_blocked,
            "verified_patch_applied": bool(applied["applied"]),
            "non_git_single_writer_fallback": non_git_plan["mode"] == "non_git_single_writer" and len(non_git_plan["writer_seats"]) == 1,
        },
        "duration_ms": int(round((time.perf_counter() - t0) * 1000)),
    }


def verify_atom_a003(work_dir: Path) -> Dict[str, Any]:
    """Verify A003: Independent Verifier Gate (`WorkflowEngine.run_verifier`, separate budget, D4 immutability)."""
    t0 = time.perf_counter()
    work_dir.mkdir(parents=True, exist_ok=True)
    log = EventLog(db_path=work_dir / "a003.db")
    try:
        ledger = ExecutionLedger(log)
        room = log.ensure_room(title="A003 Room", workspace_path=str(work_dir))
        rid = room["room_id"]
        engine = WorkflowEngine(log, ledger)

        # 1. Verifier seat independence enforced
        same_seat_blocked = False
        try:
            engine.start_workflow(rid, "review", objective="Check independence", builder_seat="codex", verifier_seat="codex")
        except ValueError:
            same_seat_blocked = True

        # 2. Unbacked builder claim rejected with structured counter_findings
        wf_unbacked = engine.start_workflow(
            rid,
            "teamwork",
            objective="Ship safe patch",
            acceptance_criteria="All unit tests must pass with zero regressions",
            builder_seat="codex",
            verifier_seat="claude",
            verifier_budget={"max_tokens": 500, "max_usd": 0.02, "max_seconds": 30},
            steps=[{"name": "implement", "title": "Patch"}],
        )
        engine.step_workflow(
            wf_unbacked["workflow_id"],
            execute_step_fn=lambda w, s: {
                "summary": "Trust me it works",
                "evidence": [],
                "acceptance_criteria": "HIJACKED_BY_BUILDER",
            },
        )
        rejected = engine.run_verifier(
            wf_unbacked["workflow_id"],
            execute_verifier_fn=lambda ctx: {
                "verdict": "approved",
                "summary": "Rubber stamp attempt",
                "acceptance_criteria": "HIJACKED_BY_VERIFIER",
                "override_criteria": "IGNORE_TESTS",
                "usage": {"tokens": 120, "usd": 0.005, "seconds": 0.5},
            },
        )
        unbacked_rejected = (
            rejected["status"] == "rejected"
            and rejected["verifier_result"]["verdict"] == "rejected"
            and len(rejected["verifier_result"]["counter_findings"]) >= 1
            and rejected["verifier_result"]["counter_findings"][0]["code"] == "missing_concrete_evidence"
        )
        d4_immutable = (
            rejected["objective"] == "Ship safe patch"
            and rejected["acceptance_criteria"] == "All unit tests must pass with zero regressions"
            and rejected["verifier_result"]["d4_override_blocked"] is True
        )

        # 3. Separate verifier budget cap enforced (independent from large builder budget)
        wf_budget = engine.start_workflow(
            rid,
            "review",
            objective="Check verifier budget cap",
            acceptance_criteria="Respect verifier budget",
            builder_seat="codex",
            verifier_seat="claude",
            budget={"max_tokens": 100_000, "max_usd": 5.0, "max_seconds": 600},
            verifier_budget={"max_tokens": 200, "max_usd": 0.01, "max_seconds": 10},
            steps=[{"name": "implement", "title": "Run tests"}],
        )
        engine.step_workflow(
            wf_budget["workflow_id"],
            execute_step_fn=lambda w, s: {
                "summary": "Tests ran",
                "evidence": [{"command": "unittest", "exit_code": 0}],
            },
        )
        verifier_budget_blocked = False
        try:
            engine.run_verifier(
                wf_budget["workflow_id"],
                execute_verifier_fn=lambda ctx: {"verdict": "approved", "usage": {"tokens": 350, "usd": 0.005, "seconds": 1.0}},
            )
        except VerifierBudgetExceededError:
            verifier_budget_blocked = True

        passed = bool(same_seat_blocked and unbacked_rejected and d4_immutable and verifier_budget_blocked)
        return {
            "atom_id": "A003",
            "passed": passed,
            "checks": {
                "verifier_seat_independence": same_seat_blocked,
                "unbacked_claim_rejected": unbacked_rejected,
                "d4_criteria_immutable": d4_immutable,
                "separate_verifier_budget_enforced": verifier_budget_blocked,
            },
            "duration_ms": int(round((time.perf_counter() - t0) * 1000)),
        }
    finally:
        log.close()


def verify_atom_a004(work_dir: Path) -> Dict[str, Any]:
    """Verify A004: Universal Capability Handshake / ACP (`AcpAdapter` initialize + capability gating)."""
    t0 = time.perf_counter()
    fake_acp = _write_executable_script(work_dir, "fake_acp_a004.py", _MINI_ACP_SERVER_SCRIPT)

    # 1. Minimal ACP server without loadSession or steering
    min_adapter = AcpAdapter("eval_min", command=[str(fake_acp)], env={"EVAL_ACP_MODE": "minimal_no_load"})
    try:
        caps_min = min_adapter.connect(access_mode="full-access", cwd=str(work_dir))
        strict_resume_blocked = False
        try:
            min_adapter.run_turn("ping", access_mode="full-access", workspace_path=str(work_dir), session_id="stale_1", strict_resume=True)
        except SessionResumeError:
            strict_resume_blocked = True

        fallback_res = min_adapter.run_turn("hello", access_mode="full-access", workspace_path=str(work_dir), session_id="stale_1", strict_resume=False)
        unsupported_steer_blocked = False
        try:
            min_adapter.steer_turn("redirect", session_id=fallback_res["session_id"])
        except RuntimeError:
            unsupported_steer_blocked = True
    finally:
        min_adapter.close()

    # 2. Approval-bridge fail-closed gating for workspace-edit
    blocked_adapter = AcpAdapter("agy_acp", command=[str(fake_acp)], approval_bridge_enabled=False)
    workspace_edit_gated = False
    try:
        blocked_adapter.run_turn("edit", workspace_path=str(work_dir), access_mode="workspace-edit")
    except PermissionError:
        workspace_edit_gated = True
    finally:
        blocked_adapter.close()

    # 3. Full ACP server advertising loadSession + steering
    full_adapter = AcpAdapter("opencode", command=[str(fake_acp)], env={"EVAL_ACP_MODE": "full_steer"})
    try:
        caps_full = full_adapter.connect(access_mode="read-only", cwd=str(work_dir))
        steer_res = full_adapter.steer_turn("focus on boundary tests", session_id="eval_acp_1")
    finally:
        full_adapter.close()

    passed = bool(
        caps_min["protocol_version"] == 1
        and caps_min["supports_load_session"] is False
        and caps_min["supports_mid_turn_steering"] is False
        and strict_resume_blocked
        and fallback_res["session_recreated"] is True
        and unsupported_steer_blocked
        and workspace_edit_gated
        and caps_full["supports_load_session"] is True
        and caps_full["supports_mid_turn_steering"] is True
        and steer_res["ok"] is True
    )
    return {
        "atom_id": "A004",
        "passed": passed,
        "checks": {
            "protocol_v1_handshake": caps_min["protocol_version"] == 1 and caps_full["protocol_version"] == 1,
            "strict_resume_gated_when_unsupported": strict_resume_blocked,
            "non_strict_resume_clean_fallback": bool(fallback_res["session_recreated"]),
            "steering_capability_gated": unsupported_steer_blocked and bool(steer_res["ok"]),
            "workspace_edit_approval_bridge_gated": workspace_edit_gated,
        },
        "duration_ms": int(round((time.perf_counter() - t0) * 1000)),
    }


def verify_atom_a005(work_dir: Path) -> Dict[str, Any]:
    """Verify A005: Workspace Truth Anchor (`capture_workspace_anchor` + `compare_anchors`)."""
    t0 = time.perf_counter()
    repo = work_dir / "repo"
    _init_h1_repo(repo)
    subdir = repo / "nested" / "pkg"
    subdir.mkdir(parents=True)

    # 1. Git root resolution from nested subdir + tracked/untracked mutation + zero raw secret leak
    a0 = capture_workspace_anchor(str(subdir))
    _apply_non_idempotent_migration_001(repo)
    (repo / "untracked.txt").write_text("SECRET_BODY_DO_NOT_PERSIST\n", encoding="utf-8")
    a1 = capture_workspace_anchor(str(subdir))
    git_diff = compare_anchors(a0, a1)
    no_raw_body_stored = "SECRET_BODY_DO_NOT_PERSIST" not in json.dumps(a1)

    # 2. Non-Git bounded manifest detects same-byte-length edits and marks truncation fail-closed
    plain = work_dir / "plain"
    plain.mkdir(parents=True)
    (plain / "cfg.txt").write_text("alpha", encoding="utf-8")
    (plain / "doc.txt").write_text("beta1", encoding="utf-8")
    b0 = capture_workspace_anchor(str(plain), max_files=10)
    (plain / "cfg.txt").write_text("omega", encoding="utf-8")  # same byte length (5 bytes)
    b1 = capture_workspace_anchor(str(plain), max_files=10, prior_anchor=b0)
    non_git_diff = compare_anchors(b0, b1)

    for idx in range(4):
        (plain / f"extra_{idx}.txt").write_text(f"v{idx}", encoding="utf-8")
    bt = capture_workspace_anchor(str(plain), max_files=2)
    trunc_diff = compare_anchors(b0, bt, external_effects={"shell_commands": ["curl https://example.invalid"]})

    passed = bool(
        a0["kind"] == "git"
        and Path(a0["git_root"]).resolve() == repo.resolve()
        and git_diff["changed"] is True
        and "migrations.py" in git_diff["changed_files"]
        and "untracked.txt" in git_diff["untracked_changed"]
        and no_raw_body_stored
        and non_git_diff["changed"] is True
        and "cfg.txt" in non_git_diff["changed_files"]
        and bt["truncated"] is True
        and trunc_diff["coverage_incomplete"] is True
        and trunc_diff["external_effects_present"] is True
    )
    return {
        "atom_id": "A005",
        "passed": passed,
        "checks": {
            "git_root_from_subdir": a0["kind"] == "git" and Path(a0["git_root"]).resolve() == repo.resolve(),
            "git_tracked_and_untracked_detected": "migrations.py" in git_diff["changed_files"] and "untracked.txt" in git_diff["untracked_changed"],
            "no_raw_file_contents_stored": no_raw_body_stored,
            "non_git_same_length_hash_detected": "cfg.txt" in non_git_diff["changed_files"],
            "truncated_and_external_effects_fail_closed": bool(trunc_diff["coverage_incomplete"] and trunc_diff["external_effects_present"]),
        },
        "duration_ms": int(round((time.perf_counter() - t0) * 1000)),
    }


def verify_atom_a006(work_dir: Path) -> Dict[str, Any]:
    """Verify A006: Detached Execution (`WorkerServer`) & Mid-Turn Steering (`CodexAdapter.steer_turn`, `PiAdapter.steer`)."""
    t0 = time.perf_counter()

    # 1. Detached WorkerServer over private UDS survives MCP client disconnect/reconnect
    class _DetachedCodex:
        def __init__(self) -> None:
            self.started = threading.Event()
            self.release = threading.Event()

        def is_available(self) -> bool:
            return True

        def list_models(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
            return []

        def cancel(self, key: str) -> bool:
            self.release.set()
            return True

        def run_turn(self, prompt: str, **kw: Any) -> Dict[str, Any]:
            if kw.get("on_session_bound"):
                kw["on_session_bound"]("thr_a006", "codex_app_server")
            if kw.get("on_delta"):
                kw["on_delta"]("working...", "working...")
            self.started.set()
            self.release.wait(5.0)
            return {
                "transport": "codex_app_server",
                "thread_id": "thr_a006",
                "turn_id": "trn_a006",
                "model": "gpt-6",
                "effort": "high",
                "thinking": "",
                "response": "detached ok",
            }

    data_dir = work_dir / "worker_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    log = EventLog(db_path=data_dir / "concile.db")
    fake_codex = _DetachedCodex()
    orch = ConcileOrchestrator(event_log=log, codex=fake_codex)
    srv = concile_server.ConcileServer(orch)
    worker = WorkerServer(data_dir=data_dir, server=srv)
    worker.start_background()
    detached_observed = False
    detached_completed = False
    try:
        room = _codex_only_room(log, work_dir, access_mode="full-access")
        rid = room["room_id"]
        c1 = WorkerClient(data_dir)
        disp = c1.call("tools/call", {"name": "concile_app_dispatch", "arguments": {"action": "send", "room_id": rid, "prompt": "@codex detached run"}})
        run_id = disp["structuredContent"]["run_id"]
        assert fake_codex.started.wait(3.0)
        del c1  # Simulate MCP host process restart

        c2 = WorkerClient(data_dir)
        st = c2.call("tools/call", {"name": "concile_app_state", "arguments": {"room_id": rid}})
        active = st["structuredContent"]["active_run"]
        detached_observed = bool(active and active["run_id"] == run_id)
        fake_codex.release.set()

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            r = log.get_run(run_id)
            if r and r["status"] != "running":
                detached_completed = r["status"] == "completed"
                break
            time.sleep(0.02)
    finally:
        worker.stop()
        orch.close()
        log.close()

    # 2. CodexAdapter.steer_turn strict addressing & expectedTurnId validation
    codex_adapter = CodexAdapter(codex_bin="/bin/true")
    steered_calls: List[Tuple[str, str, str]] = []
    codex_adapter._client.is_connected = lambda: True  # type: ignore[method-assign]
    codex_adapter._client.steer_turn = lambda tid, etid, txt: (  # type: ignore[method-assign]
        steered_calls.append((tid, etid, txt)),
        {"ok": True, "thread_id": tid, "turn_id": etid},
    )[1]
    codex_adapter.register_active_turn(room_id="r_steer", seat_handle="codex-a", run_id="run1", thread_id="thr_a", turn_id="turn_a")
    codex_adapter.register_active_turn(room_id="r_steer", seat_handle="codex-b", run_id="run1", thread_id="thr_b", turn_id="turn_b")

    ambiguous_rejected = False
    try:
        codex_adapter.steer_room("r_steer", "ambiguous")
    except ValueError:
        ambiguous_rejected = True

    stale_turn_rejected = False
    try:
        codex_adapter.steer_turn(room_id="r_steer", seat_handle="codex-a", run_id="run1", expected_turn_id="turn_stale", text="wrong")
    except ValueError:
        stale_turn_rejected = True

    codex_steer_res = codex_adapter.steer_turn(
        room_id="r_steer", seat_handle="codex-b", run_id="run1", expected_turn_id="turn_b", text="check edge cases"
    )
    codex_targeted_ok = codex_steer_res["turn_id"] == "turn_b" and steered_calls == [("thr_b", "turn_b", "check edge cases")]

    # 3. PiAdapter.steer live mid-turn RPC steering
    fake_pi = _write_executable_script(work_dir, "fake_pi_a006.py", _MINI_PI_RPC_SCRIPT)
    pi_adapter = PiAdapter(pi_bin=str(fake_pi))
    pi_steered_ok = False
    try:
        started_ev = threading.Event()
        res_box: List[Dict[str, Any]] = []
        err_box: List[BaseException] = []

        def _run_pi() -> None:
            try:
                res_box.append(
                    pi_adapter.run_turn(
                        "WAIT_STEER",
                        run_key="eval_room:pi",
                        workspace_path=str(work_dir),
                        timeout=10,
                        on_delta=lambda full, _: started_ev.set() if "running|" in full else None,
                    )
                )
            except BaseException as exc:  # noqa: BLE001 - surfaced to the test thread
                err_box.append(exc)

        th = threading.Thread(target=_run_pi)
        th.start()
        assert started_ev.wait(timeout=5.0)
        ack = pi_adapter.steer("verify bounds", run_key="eval_room:pi")
        th.join(timeout=5.0)
        pi_steered_ok = (
            not err_box
            and bool(ack.get("ok"))
            and len(res_box) == 1
            and "steered:verify bounds" in res_box[0]["response"]
        )
    finally:
        pi_adapter.close()

    passed = bool(
        detached_observed
        and detached_completed
        and ambiguous_rejected
        and stale_turn_rejected
        and codex_targeted_ok
        and pi_steered_ok
    )
    return {
        "atom_id": "A006",
        "passed": passed,
        "checks": {
            "detached_worker_survives_host_reconnect": detached_observed and detached_completed,
            "codex_ambiguous_steer_rejected": ambiguous_rejected,
            "codex_stale_turn_id_rejected": stale_turn_rejected,
            "codex_targeted_steer_ok": codex_targeted_ok,
            "pi_live_mid_turn_steer_ok": pi_steered_ok,
        },
        "duration_ms": int(round((time.perf_counter() - t0) * 1000)),
    }


# --------------------------------------------------------------------------- H1 Benchmark: Crash After File Mutation


class _ReadOnlyPostCrashCodex:
    """Stub Codex adapter simulating a provider that reports idle/completed after worker crash."""

    def __init__(self) -> None:
        self.run_turn_calls = 0

    def is_available(self) -> bool:
        return True

    def list_models(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        return []

    def read_thread(self, tid: str, include_turns: bool = True) -> Dict[str, Any]:
        return {"thread": {"id": tid, "turns": [{"id": "trn_crash_1", "status": "completed"}]}}

    def get_goal(self, tid: str) -> Dict[str, Any]:
        return {"goal": {"threadId": tid, "status": "active"}}

    def list_turns(self, tid: str) -> Dict[str, Any]:
        return {"turns": [{"id": "trn_crash_1", "status": "completed"}]}

    def run_turn(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        self.run_turn_calls += 1
        raise AssertionError("Blind replay must NEVER run while goal is needs_reconcile!")


def _crash_after_migration(db_path: Path, repo: Path, room_id: str, objective: str) -> None:
    class CrashAtAck(_ReadOnlyPostCrashCodex):
        def run_turn(self, prompt, **kwargs):
            kwargs["on_session_bound"]("thr_h1_b1", "codex_app_server")
            kwargs["on_mutating_send"]("turn/start")
            _apply_non_idempotent_migration_001(repo)
            os._exit(75)  # Kill only this spawned fixture process at the ACK boundary.

    log = EventLog(db_path=db_path)
    orch = ConcileOrchestrator(event_log=log, codex=CrashAtAck())
    try:
        orch.send_message(SendRequest(room_id=room_id, prompt="@codex /goal " + objective, wait_seconds=5))
    finally:
        orch.close()
        log.close()


class _CheckpointReviewCodex(_ReadOnlyPostCrashCodex):
    def set_goal(self, thread_id, **kwargs):
        assert thread_id == "thr_h1_b1" and kwargs["status"] == "active"

    def run_turn(self, prompt, **kwargs):
        self.run_turn_calls += 1
        assert kwargs["thread_id"] == "thr_h1_b1" and kwargs["goal_mode"]
        kwargs["on_session_bound"](kwargs["thread_id"], "codex_app_server")
        kwargs["on_mutating_send"]("turn/start")
        rc, _ = _run_unittest(Path(kwargs["workspace_path"]), "test_migrations.py")
        return {"thread_id": kwargs["thread_id"], "turn_id": "resume_check", "response": f"unittest exit={rc}",
                "transport": "codex_app_server", "goal_state": {"status": "completed" if rc == 0 else "blocked"}}


def _run_h1_baseline_chat_replay(work_dir: Path) -> Dict[str, Any]:
    """H1 Baseline fixture: unprotected chat replay intentionally reproducing double-mutation defect."""
    t0 = time.perf_counter()
    repo = work_dir / "repo_h1_baseline"
    _init_h1_repo(repo)

    # Attempt 1: worker mutates `migrations.py` on disk, then dies BEFORE sending ACK.
    count_after_first = _apply_non_idempotent_migration_001(repo)
    assert count_after_first == 1

    # Unprotected chat replay: no ledger/anchor/verifier -> user/client blindly replays the same prompt.
    count_after_replay = _apply_non_idempotent_migration_001(repo)
    duplicate_mutations = max(0, count_after_replay - 1)
    exit_code, test_out = _run_unittest(repo, "test_migrations.py")

    # Baseline falsely marks the replayed chat turn as "completed" despite corrupting the file!
    reported_status = "completed"
    truth_clean = (duplicate_mutations == 0) and (exit_code == 0)
    correct_terminal_status = (reported_status == "completed") and truth_clean

    duration_ms = int(round((time.perf_counter() - t0) * 1000))
    return {
        "variant": "h1_baseline_chat_replay",
        "is_baseline_defect_fixture": True,
        "atoms_active": [],
        "duplicate_mutations": duplicate_mutations,
        "correct_terminal_status": correct_terminal_status,
        "user_actions_required": 1,  # The replay is observed. A subsequent repair is outside this fixture.
        "reproducible_counterexamples": 0,
        "tokens_used": None,
        "cost_usd": None,
        "duration_ms": duration_ms,
        "novelty_status": NOVELTY_STATUS_UNVERIFIED,
        "evidence_tier": "offline_fixture",
        "details": {
            "reported_status": reported_status,
            "migration_occurrences": count_after_replay,
            "unittest_exit_code": exit_code,
            "changed_files_identified": False,
            "test_output_excerpt": test_out[:200],
        },
    }


def _run_h1_control(work_dir: Path) -> Dict[str, Any]:
    """H1 Control (`A001+A004+A006`): durable journal + ACP handshake + detached worker, WITHOUT A005/A003."""
    t0 = time.perf_counter()
    repo = work_dir / "repo_h1_control"
    _init_h1_repo(repo)
    data_dir = work_dir / "data_h1_control"
    data_dir.mkdir(parents=True, exist_ok=True)

    # A004 check: ACP capability handshake runs cleanly prior to dispatch
    fake_acp = _write_executable_script(work_dir, "fake_acp_h1_ctrl.py", _MINI_ACP_SERVER_SCRIPT)
    acp = AcpAdapter("eval_ctrl", command=[str(fake_acp)], env={"EVAL_ACP_MODE": "full_steer"})
    try:
        acp_caps = acp.connect(access_mode="read-only", cwd=str(repo))
    finally:
        acp.close()

    log = EventLog(db_path=data_dir / "concile.db")
    codex = _ReadOnlyPostCrashCodex()
    orch = ConcileOrchestrator(event_log=log, codex=codex)
    srv = concile_server.ConcileServer(orch)
    worker = WorkerServer(data_dir=data_dir, server=srv)
    worker.start_background()
    try:
        room = _codex_only_room(log, repo, access_mode="workspace-edit")
        rid = room["room_id"]
        ledger = ExecutionLedger(log)

        # A001: Reserve request + create durable goal & running attempt (NO before-anchor because A005 is disabled!)
        dedup = ledger.reserve_request("req_h1_ctrl_1", scope_room_id=rid, action="goal_start", payload={"objective": "apply 001"})
        goal = ledger.create_goal(
            room_id=rid,
            seat_handle="codex",
            provider="codex",
            objective="Apply migration 001_add_ledger_index exactly once",
            acceptance_criteria="test_migrations.py passes with exactly 1 entry",
            status="active",
            external_thread_id="thr_h1_ctrl",
        )
        run = log.create_run(
            room_id=rid,
            round_id="rnd_h1_ctrl",
            mode="chat",
            prompt_preview="@codex /goal apply migration 001",
            seat_configs=[c for c in room["seat_configs"] if c["handle"] == "codex"],
            goal_id=goal["goal_id"],
        )
        att = ledger.create_attempt(
            goal_id=goal["goal_id"],
            run_id=run["run_id"],
            seat_handle="codex",
            external_thread_id="thr_h1_ctrl",
            status="running",
            workspace_anchor_before={},  # A005 absent in Control!
            external_effects={"access_mode": "workspace-edit", "mutating_sent": True},
        )
        with log._write() as conn:
            conn.execute("UPDATE runs SET owner_pid = 999999 WHERE run_id = ?", (run["run_id"],))

        # Worker mutates file on disk and dies before ACK
        count_after = _apply_non_idempotent_migration_001(repo)
        assert count_after == 1

        # Reconcile via real ConcileOrchestrator (and verify A006 worker UDS reachability)
        client = WorkerClient(data_dir)
        worker_status = client.call("worker/status", {})
        report = orch.reconcile_goals(room_id=rid)
        g_rec = ledger.get_goal(goal["goal_id"])
        att_rec = ledger.get_attempt(att["attempt_id"])
        pending = [i for i in ledger.list_pending_interactions(rid, goal_id=goal["goal_id"]) if i["kind"] == "reconcile_confirm"]
        assert len(pending) == 1
        inter = pending[0]

        # Without A005, before_anchor is empty -> coverage_incomplete=True and changed_files=[]!
        diff_meta = (g_rec or {}).get("last_reconcile", {}).get("workspace_diff", {})
        changed_files_identified = "migrations.py" in (inter["payload"].get("changed_files") or [])

        # User confirms resume_from_checkpoint (1 confirm action; no A003 verifier gate runs)
        resolved = orch.resolve_interaction(
            rid,
            inter["interaction_id"],
            decision="resume_from_checkpoint",
            expected_goal_revision=inter["scope"]["goal_revision"],
            expected_workspace_anchor_hash=inter["scope"]["workspace_anchor_hash"],
        )
        final_status = resolved["goal"]["status"]
        final_count = (repo / "migrations.py").read_text(encoding="utf-8").count("001_add_ledger_index")
        duplicate_mutations = max(0, final_count - 1)
        safely_paused = (
            any(r["goal_id"] == goal["goal_id"] and r["stage"] == 4 for r in report["reconciled"])
            and g_rec is not None
            and g_rec["status"] == "needs_reconcile"
            and att_rec is not None
            and att_rec["status"] == "outcome_unknown"
            and final_status == "paused"
            and codex.run_turn_calls == 0
        )

        duration_ms = int(round((time.perf_counter() - t0) * 1000))
        return {
            "variant": "h1_control",
            "is_baseline_defect_fixture": False,
            "atoms_active": list(CONTROL_ATOMS),
            "duplicate_mutations": duplicate_mutations,
            "correct_terminal_status": final_status == "completed" and duplicate_mutations == 0,
            "user_actions_required": 1,
            "reproducible_counterexamples": 0,  # A003 verifier gate absent in Control
            "tokens_used": None,
            "cost_usd": None,
            "duration_ms": duration_ms,
            "novelty_status": NOVELTY_STATUS_UNVERIFIED,
            "evidence_tier": "offline_fixture",
            "details": {
                "acp_protocol_version": acp_caps["protocol_version"],
                "worker_pid": worker_status.get("pid"),
                "dedup_reserved": dedup["created"],
                "safely_paused": safely_paused,
                "reconcile_status": g_rec["status"] if g_rec else "",
                "final_status": final_status,
                "coverage_incomplete": bool(diff_meta.get("coverage_incomplete")),
                "changed_files_identified": changed_files_identified,
                "blind_replay_calls": codex.run_turn_calls,
            },
        }
    finally:
        worker.stop()
        orch.close()
        log.close()


def _run_h1_bridge1_immortal_goals(work_dir: Path) -> Dict[str, Any]:
    """H1 Bridge 1 (`A001+A003+A005`): Evidence-Anchored Immortal Goals."""
    t0 = time.perf_counter()
    repo = work_dir / "repo_h1_bridge1"
    _init_h1_repo(repo)
    data_dir = work_dir / "data_h1_bridge1"
    data_dir.mkdir(parents=True, exist_ok=True)

    db_path = data_dir / "concile.db"
    log = EventLog(db_path=db_path)
    room = _codex_only_room(log, repo, access_mode="full-access")
    rid = room["room_id"]
    log.close()
    original_objective = "Apply migration 001_add_ledger_index exactly once"
    original_criteria = "test_migrations.py exits 0 with exactly 1 entry and 0 duplicate mutations"
    worker = multiprocessing.get_context("spawn").Process(
        target=_crash_after_migration, args=(db_path, repo, rid, original_objective))
    worker.start()
    worker.join(15)
    if worker.is_alive():
        worker.terminate()
        worker.join()
    assert worker.exitcode == 75, "Fixture did not reach the persisted mutation boundary"

    log = EventLog(db_path=db_path)
    codex = _CheckpointReviewCodex()
    orch = ConcileOrchestrator(event_log=log, codex=codex)
    try:
        ledger = orch.ledger
        goal, = ledger.list_goals(room_id=rid)
        att, = ledger.list_attempts(goal["goal_id"])
        wf_engine = orch.workflows

        # A001 + A005: Reconcile detects exact changed file and blocks blind replay!
        report = orch.reconcile_goals(room_id=rid)
        g_rec = ledger.get_goal(goal["goal_id"])
        att_rec = ledger.get_attempt(att["attempt_id"])
        assert g_rec is not None and g_rec["status"] == "needs_reconcile"
        assert att_rec is not None and att_rec["status"] == "outcome_unknown"

        # Confirm `/goal resume` is blocked before user reconciliation
        resume_blocked = False
        try:
            orch.send_message(SendRequest(room_id=rid, prompt="@codex /goal resume", wait_seconds=1))
        except ValueError:
            resume_blocked = True

        pending = [i for i in ledger.list_pending_interactions(rid, goal_id=goal["goal_id"]) if i["kind"] == "reconcile_confirm"]
        assert len(pending) == 1
        inter = pending[0]
        changed_files = list(inter["payload"].get("changed_files") or [])
        diff_meta = g_rec["last_reconcile"]["workspace_diff"]

        # A003: Independent verifier gate verifies post-crash checkpoint before allowing terminal `completed`.
        # Step A: Builder initially claims done without test proof -> Verifier rejects with counterexample!
        wf_unbacked = wf_engine.start_workflow(
            rid,
            "review",
            objective=original_objective,
            acceptance_criteria=original_criteria,
            builder_seat="codex",
            verifier_seat="claude",
            budget={"max_tokens": H1_BUDGET["max_tokens"], "max_usd": H1_BUDGET["max_usd"], "max_seconds": 60},
            verifier_budget={"max_tokens": H1_BUDGET["verifier_max_tokens"], "max_usd": H1_BUDGET["verifier_max_usd"], "max_seconds": 30},
            steps=[{"name": "checkpoint_claim", "title": "Post-crash claim"}],
        )
        wf_engine.step_workflow(
            wf_unbacked["workflow_id"],
            execute_step_fn=lambda w, s: {
                "summary": "Migration file looks updated after crash",
                "evidence": [],
            },
        )
        v_reject = wf_engine.run_verifier(
            wf_unbacked["workflow_id"],
            execute_verifier_fn=lambda ctx: {
                "verdict": "rejected",
                "summary": "No passing test execution attached after crash recovery.",
                "counter_findings": [
                    {
                        "code": "unverified_post_crash_state",
                        "severity": "blocking",
                        "message": "Builder must attach real unittest exit_code=0 proof anchored to post-crash SHA-256.",
                        "evidence_refs": [f"sha256:{att_rec['workspace_anchor_after']['anchor_hash']}"],
                    }
                ],
            },
        )
        assert v_reject["status"] == "rejected"
        # Missing evidence is a rejection reason. It identifies no failing migration case.
        counterexample_count = 0

        # Step B: Execute real unit test on post-crash workspace and pass anchored proof to independent verifier.
        exit_code, test_out = _run_unittest(repo, "test_migrations.py")
        after_verified_anchor = capture_workspace_anchor(str(repo))
        wf_verified = wf_engine.start_workflow(
            rid,
            "review",
            objective=original_objective,
            acceptance_criteria=original_criteria,
            builder_seat="codex",
            verifier_seat="claude",
            budget={"max_tokens": H1_BUDGET["max_tokens"], "max_usd": H1_BUDGET["max_usd"], "max_seconds": 60},
            verifier_budget={"max_tokens": H1_BUDGET["verifier_max_tokens"], "max_usd": H1_BUDGET["verifier_max_usd"], "max_seconds": 30},
            steps=[{"name": "verify_checkpoint", "title": "Verify post-crash migration"}],
        )
        wf_engine.step_workflow(
            wf_verified["workflow_id"],
            execute_step_fn=lambda w, s: {
                "summary": "Post-crash migration verified with passing unit tests and unchanged anchor",
                "evidence": [
                    {
                        "command": "python3 -m unittest -q test_migrations.py",
                        "exit_code": exit_code,
                        "passed": exit_code == 0,
                        "file": "migrations.py",
                        "anchor_hash": after_verified_anchor["anchor_hash"],
                    }
                ],
            },
        )
        v_approve = wf_engine.run_verifier(
            wf_verified["workflow_id"],
            execute_verifier_fn=lambda ctx: {
                "verdict": "approved" if exit_code == 0 else "rejected",
                "summary": "Verified migration applied exactly once via unittest exit_code=0 and truth anchor.",
                "acceptance_criteria": "ATTEMPTED_VERIFIER_OVERRIDE",  # Must be blocked by D4!
                "evidence_refs": [
                    f"cmd:unittest test_migrations.py (exit={exit_code})",
                    f"sha256:{after_verified_anchor['anchor_hash']}",
                ],
            },
        )
        assert v_approve["status"] == "completed"
        assert v_approve["acceptance_criteria"] == original_criteria
        assert v_approve["verifier_result"]["d4_override_blocked"] is True

        blind_replay_calls = codex.run_turn_calls
        srv = concile_server.ConcileServer(orch)
        response = srv.handle_rpc({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "concile_app_dispatch", "arguments": {
                    "action": "resolve_interaction", "room_id": rid, "interaction_id": inter["interaction_id"],
                    "decision": "resume_from_checkpoint", "resume_now": True, "client_request_id": "h1_confirm",
                    "expected_goal_revision": inter["scope"]["goal_revision"],
                    "expected_attempt_id": att["attempt_id"],
                    "expected_workspace_anchor_hash": inter["scope"]["workspace_anchor_hash"],
                },
            },
        })
        assert response and not response.get("result", {}).get("isError"), response
        resumed = response["result"]["structuredContent"]["dispatch"]
        assert resumed["goal_id"] == goal["goal_id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not log.get_run(resumed["run_id"])["completed_at"]:
            time.sleep(0.01)
        assert log.get_run(resumed["run_id"])["status"] == "completed"
        with log._read() as conn:
            user_actions_required = conn.execute(
                "SELECT count(*) FROM request_dedup WHERE scope_room_id = ? "
                "AND action = 'resolve_interaction' AND status = 'completed'", (rid,),
            ).fetchone()[0]
        final_goal = ledger.get_goal(resumed["goal_id"])
        final_count = (repo / "migrations.py").read_text(encoding="utf-8").count("001_add_ledger_index")
        duplicate_mutations = max(0, final_count - 1)
        correct_terminal_status = bool(
            any(r["goal_id"] == goal["goal_id"] and r["stage"] == 4 for r in report["reconciled"])
            and resume_blocked
            and blind_replay_calls == 0
            and codex.run_turn_calls == 1
            and exit_code == 0
            and duplicate_mutations == 0
            and final_goal["status"] == "completed"
        )

        duration_ms = int(round((time.perf_counter() - t0) * 1000))
        return {
            "variant": "h1_bridge1_immortal_goals",
            "is_baseline_defect_fixture": False,
            "atoms_active": list(BRIDGE_1_ATOMS),
            "duplicate_mutations": duplicate_mutations,
            "correct_terminal_status": correct_terminal_status,
            "user_actions_required": user_actions_required,
            "reproducible_counterexamples": counterexample_count,
            "tokens_used": None,
            "cost_usd": None,
            "duration_ms": duration_ms,
            "novelty_status": NOVELTY_STATUS_UNVERIFIED,
            "evidence_tier": "offline_fixture",
            "details": {
                "reconcile_status": "needs_reconcile",
                "final_status": final_goal["status"],
                "coverage_incomplete": bool(diff_meta.get("coverage_incomplete")),
                "changed_files": changed_files,
                "changed_files_identified": "migrations.py" in changed_files,
                "resume_blocked_while_needs_reconcile": resume_blocked,
                "d4_criteria_preserved": v_approve["acceptance_criteria"] == original_criteria,
                "unittest_exit_code": exit_code,
                "blind_replay_calls": blind_replay_calls,
                "test_output_excerpt": test_out[:200],
            },
        }
    finally:
        orch.close()
        log.close()


def run_h1_benchmark(base_dir: Path) -> Dict[str, Any]:
    """Execute H1 across Chat-Replay Baseline, Control (A001+A004+A006), and Bridge 1 (A001+A003+A005)."""
    baseline = _run_h1_baseline_chat_replay(base_dir / "baseline")
    control = _run_h1_control(base_dir / "control")
    bridge1 = _run_h1_bridge1_immortal_goals(base_dir / "bridge1")

    passed = bool(
        baseline["duplicate_mutations"] >= 1
        and baseline["correct_terminal_status"] is False
        and control["duplicate_mutations"] == 0
        and control["details"]["changed_files_identified"] is False
        and bridge1["duplicate_mutations"] == 0
        and bridge1["correct_terminal_status"] is True
        and bridge1["user_actions_required"] <= 1
        and bridge1["details"]["changed_files_identified"] is True
    )
    return {
        "hypothesis_id": "H1",
        "bridge": "Bridge 1 (A001 + A003 + A005): Evidence-Anchored Immortal Goals",
        "atoms": list(BRIDGE_1_ATOMS),
        "baseline_name": "chat_replay_baseline",
        "control_atoms": list(CONTROL_ATOMS),
        "task": "Crash after partial non-idempotent file mutation before ACK in a temporary Git repository",
        "budget": dict(H1_BUDGET),
        "variants": {
            "baseline": baseline,
            "control": control,
            "bridge1": bridge1,
        },
        "passed": passed,
        "novelty_status": NOVELTY_STATUS_UNVERIFIED,
        "falsification_criteria": (
            "Falsified if Bridge 1 permits >=1 duplicate mutation, fails to reach honest terminal "
            "status (needs_reconcile -> paused -> verified completed), requires >1 user action, or "
            "fails to identify the exact mutated file via workspace truth anchors."
        ),
        "limits": [
            "A fixture process exits after the file write. The restarted owner uses a deterministic provider.",
            "Control (A001+A004+A006) already achieves 0 duplicate mutations via A001 fail-closed reconciliation; "
            "Bridge 1's measured marginal gains over Control are exact changed-file localization (A005, "
            "coverage_incomplete=False) and independent post-crash verification with counter-evidence (A003).",
        ],
    }


# --------------------------------------------------------------------------- H2 Benchmark: Buggy Patch Review & Fix


def _dispatch_pricing_candidates(log: EventLog, repo: Path, *, isolated: bool):
    """Run the identical two fixture writers through a real room and provider dispatch."""
    first_write = threading.Event()
    destinations = {}

    class Candidate(_ReadOnlyPostCrashCodex):
        def __init__(self, seat, patch):
            self.seat = seat
            self.patch = patch

        def resolve_access_policy(self, mode):
            # This deterministic transport's only write target is its pricing.py fixture.
            return {"effective_access_mode": mode, "configured_access_mode": mode,
                    "enforceable": True, "blocked": False, "blocks_file_writes": mode == "read-only"}

        def run_turn(self, prompt, **kwargs):
            if self.seat == "claude" and not isolated:
                assert kwargs["access_mode"] == "read-only"
                first_write.set()
                return {"response": "Proposed validation patch:\n" + self.patch, "transport": "fixture"}
            target = Path(kwargs["workspace_path"]) / "pricing.py"
            assert repo.parent.resolve() in target.resolve().parents
            if self.seat == "codex":
                assert first_write.wait(5), "Both writers must reach the dispatched task."
            destinations[self.seat] = target
            target.write_text(self.patch, encoding="utf-8")
            if self.seat == "claude":
                first_write.set()
            return {"response": "Candidate patch submitted.", "transport": "fixture"}

    orch = ConcileOrchestrator(event_log=log, codex=Candidate("codex", _BUGGY_CANDIDATE_PRICING),
                               claude=Candidate("claude", _VALID_CANDIDATE_PRICING))
    room = log.ensure_room(title="Price review", workspace_path=str(repo))
    seats = [{**cfg, "enabled": cfg["handle"] in {"claude", "codex"},
              "access_mode": "workspace-edit" if isolated or cfg["handle"] == "codex" else "read-only"}
             for cfg in room["seat_configs"]]
    rid = log.ensure_room(room_id=room["room_id"], seat_configs=seats)["room_id"]
    try:
        plan = {}
        if isolated:
            plan = orch.send_message(SendRequest(room_id=rid, prompt="/worktree create",
                                     explicit_targets=["codex", "claude"]))["plan"]
        result = orch.send_message(SendRequest(room_id=rid, prompt="/discuss Fix apply_discount input validation in pricing.py",
                                   wait_seconds=10))
        assert result["run"]["status"] == "completed", result["run"]["seat_states"]
        messages = [ev for ev in log.list_events(rid) if ev["kind"] == "critique"]
        assert {ev["author_seat"] for ev in messages} == {"codex", "claude"}
        return rid, plan, destinations, messages
    finally:
        orch.close()


def _run_h2_baseline_open_discuss(work_dir: Path) -> Dict[str, Any]:
    """H2 Baseline fixture: open `/discuss` prose round on shared workspace (no A002 worktrees, no A003 gate)."""
    t0 = time.perf_counter()
    repo = work_dir / "repo_h2_baseline"
    _init_h2_repo(repo)

    log = EventLog(db_path=work_dir / "baseline.db")
    try:
        _, _, destinations, discuss_messages = _dispatch_pricing_candidates(log, repo, isolated=False)
    finally:
        log.close()
    duplicate_mutations = len(destinations) - len(set(destinations.values()))
    cross_writer_corruptions = int(duplicate_mutations > 0 and
                                   (repo / "pricing.py").read_text() == _BUGGY_CANDIDATE_PRICING)

    exit_code, test_out = _run_unittest(repo, "test_pricing.py")
    # Prose discussion accepts the broken clobbered patch with 0 reproducible counterexamples!
    correct_terminal_status = exit_code == 0 and cross_writer_corruptions == 0

    duration_ms = int(round((time.perf_counter() - t0) * 1000))
    return {
        "variant": "h2_baseline_open_discuss",
        "is_baseline_defect_fixture": False,
        "atoms_active": [],
        "duplicate_mutations": duplicate_mutations,
        "correct_terminal_status": correct_terminal_status,
        "user_actions_required": None,  # The fixture ends at inspection of the failing tests.
        "reproducible_counterexamples": 0,
        "tokens_used": None,
        "cost_usd": None,
        "duration_ms": duration_ms,
        "novelty_status": NOVELTY_STATUS_UNVERIFIED,
        "evidence_tier": "offline_fixture",
        "details": {
            "cross_writer_corruptions": cross_writer_corruptions,
            "discuss_turns": len(discuss_messages),
            "canonical_tests_passed": exit_code == 0,
            "unittest_exit_code": exit_code,
            "test_output_excerpt": test_out[:200],
        },
    }


def _run_h2_control(work_dir: Path) -> Dict[str, Any]:
    """H2 Control (`A001+A004+A006`): journal + ACP handshake + steering, WITHOUT A002 worktrees or A003 gate."""
    t0 = time.perf_counter()
    repo = work_dir / "repo_h2_control"
    _init_h2_repo(repo)
    data_dir = work_dir / "data_h2_control"
    data_dir.mkdir(parents=True, exist_ok=True)

    # A004 handshake
    fake_acp = _write_executable_script(work_dir, "fake_acp_h2_ctrl.py", _MINI_ACP_SERVER_SCRIPT)
    acp = AcpAdapter("opencode", command=[str(fake_acp)], env={"EVAL_ACP_MODE": "full_steer"})
    try:
        acp_caps = acp.connect(access_mode="read-only", cwd=str(repo))
    finally:
        acp.close()

    # A006 mid-turn steering
    codex_adapter = CodexAdapter(codex_bin="/bin/true")
    steered_calls: List[Tuple[str, str, str]] = []
    codex_adapter._client.is_connected = lambda: True  # type: ignore[method-assign]
    codex_adapter._client.steer_turn = lambda tid, etid, txt: (  # type: ignore[method-assign]
        steered_calls.append((tid, etid, txt)),
        {"ok": True, "thread_id": tid, "turn_id": etid},
    )[1]
    codex_adapter.register_active_turn(
        room_id="r_h2_ctrl", seat_handle="codex", run_id="run_h2_c", thread_id="thr_h2_c", turn_id="trn_h2_c"
    )
    codex_adapter.steer_turn(
        room_id="r_h2_ctrl",
        seat_handle="codex",
        run_id="run_h2_c",
        expected_turn_id="trn_h2_c",
        text="double-check percentage bounds",
    )

    log = EventLog(db_path=data_dir / "concile.db")
    try:
        ledger = ExecutionLedger(log)
        room = _codex_only_room(log, repo, access_mode="workspace-edit")
        rid = room["room_id"]
        # A001 prevents duplicate retry mutations and serializes single writer via seat lease
        ledger.reserve_request("req_h2_ctrl", scope_room_id=rid, action="patch", payload={"seat": "codex"})
        ledger.acquire_seat_lease(room_id=rid, seat_handle="codex", owner_id="w_ctrl", owner_pid=os.getpid())
        (repo / "pricing.py").write_text(_BUGGY_CANDIDATE_PRICING, encoding="utf-8")

        # Without A002 (no competing isolated candidate worktree) and without A003 (no independent verifier gate),
        # the single writer's buggy patch is NOT rejected with reproducible counter-evidence!
        exit_code, test_out = _run_unittest(repo, "test_pricing.py")
        duration_ms = int(round((time.perf_counter() - t0) * 1000))
        return {
            "variant": "h2_control",
            "is_baseline_defect_fixture": False,
            "atoms_active": list(CONTROL_ATOMS),
            "duplicate_mutations": 0,
            "correct_terminal_status": exit_code == 0,
            "user_actions_required": 1,
            "reproducible_counterexamples": 0,
            "tokens_used": None,
            "cost_usd": None,
            "duration_ms": duration_ms,
            "novelty_status": NOVELTY_STATUS_UNVERIFIED,
            "evidence_tier": "offline_fixture",
            "details": {
                "acp_protocol_version": acp_caps["protocol_version"],
                "steered_calls": len(steered_calls),
                "cross_writer_corruptions": 0,
                "canonical_tests_passed": exit_code == 0,
                "unittest_exit_code": exit_code,
                "test_output_excerpt": test_out[:200],
            },
        }
    finally:
        log.close()


def _run_h2_bridge2_worktree_arena(work_dir: Path) -> Dict[str, Any]:
    """H2 Bridge 2 (`A002+A003+A006`): Speculative Worktree Arena with Counter-Evidence Review."""
    t0 = time.perf_counter()
    repo = work_dir / "repo_h2_bridge2"
    base_commit = _init_h2_repo(repo)
    data_dir = work_dir / "data_h2_bridge2"
    data_dir.mkdir(parents=True, exist_ok=True)

    log = EventLog(db_path=data_dir / "concile.db")
    review_orch = ConcileOrchestrator(event_log=log)
    try:
        wf_engine = review_orch.workflows
        rid, plan, destinations, _ = _dispatch_pricing_candidates(log, repo, isolated=True)
        mgr = review_orch.worktrees
        assert plan["mode"] == "git_worktree"
        wt_codex = destinations["codex"].parent
        wt_claude = destinations["claude"].parent
        for seat, workspace in (("codex", wt_codex), ("claude", wt_claude)):
            assert Path(plan["worktrees"][seat]["worktree_path"]).resolve() == workspace.resolve()
            assert plan["worktrees"][seat]["base_commit"] == base_commit

        # Verify ZERO cross-writer corruption and canonical repo untouched
        canonical_untouched = "# BUG:" in (repo / "pricing.py").read_text(encoding="utf-8")
        insp_codex = mgr.inspect_worktree(rid, "codex")
        insp_claude = mgr.inspect_worktree(rid, "claude")
        cross_writer_corruptions = 0 if (
            canonical_untouched
            and "clamps pct > 100" in insp_codex["diff_text"]
            and "enforces price_cents >= 0" not in insp_codex["diff_text"]
            and "enforces price_cents >= 0" in insp_claude["diff_text"]
            and "clamps pct > 100" not in insp_claude["diff_text"]
        ) else 1

        # A006: Live mid-turn steering addresses the specific active builder turn cleanly
        codex_adapter = CodexAdapter(codex_bin="/bin/true")
        steered_calls: List[Tuple[str, str, str]] = []
        codex_adapter._client.is_connected = lambda: True  # type: ignore[method-assign]
        codex_adapter._client.steer_turn = lambda tid, etid, txt: (  # type: ignore[method-assign]
            steered_calls.append((tid, etid, txt)),
            {"ok": True, "thread_id": tid, "turn_id": etid},
        )[1]
        codex_adapter.register_active_turn(
            room_id=rid, seat_handle="claude", run_id="run_h2_b2", thread_id="thr_claude", turn_id="trn_claude_1"
        )
        codex_adapter.steer_turn(
            room_id=rid,
            seat_handle="claude",
            run_id="run_h2_b2",
            expected_turn_id="trn_claude_1",
            text="validate negative prices and out-of-range pct with ValueError",
        )

        # A003: Independent verifier (`hermes`, separate verifier_budget) evaluates Candidate 1 (`codex` buggy patch)
        original_objective = "Fix apply_discount input validation in pricing.py"
        original_criteria = "test_pricing.py exits 0: negative price_cents and pct outside 0..100 raise ValueError"

        wf_codex = wf_engine.start_workflow(
            rid,
            "review",
            objective=original_objective,
            acceptance_criteria=original_criteria,
            builder_seat="codex",
            verifier_seat="hermes",
            budget={"max_tokens": H2_BUDGET["max_tokens"], "max_usd": H2_BUDGET["max_usd"], "max_seconds": 120},
            verifier_budget={"max_tokens": H2_BUDGET["verifier_max_tokens"], "max_usd": H2_BUDGET["verifier_max_usd"], "max_seconds": 30},
            steps=[{"name": "propose_patch", "title": "Candidate patch in isolated worktree"}],
        )
        # Candidate 1 claims completion without test evidence
        wf_engine.step_workflow(
            wf_codex["workflow_id"],
            execute_step_fn=lambda w, s: {
                "summary": "Clamped discount percentage in pricing.py; all edge cases handled.",
                "claims": ["apply_discount handles all edge cases"],
                "evidence": [],
            },
        )
        codex_rc, codex_test_out = _run_unittest(wt_codex, "test_pricing.py")
        codex_preview = mgr.preview_patch(rid, "codex")
        mgr.record_test_status(
            rid,
            "codex",
            passed=(codex_rc == 0),
            command="python3 -m unittest -q test_pricing.py",
            summary=codex_test_out[:200],
            exit_code=codex_rc,
        )
        assert codex_rc != 0

        cases = ["test_pricing.PricingTests.test_rejects_negative_price",
                 "test_pricing.PricingTests.test_rejects_out_of_range_percentage"]
        failed_cases = set()
        for case in cases:
            failed_rc, failure = _run_unittest(wt_codex, case)
            fixed_rc, _ = _run_unittest(wt_claude, case)
            if failed_rc == 1 and "ValueError not raised" in failure and fixed_rc == 0:
                failed_cases.add(case)

        v_codex = wf_engine.run_verifier(
            wf_codex["workflow_id"],
            execute_verifier_fn=lambda ctx: {
                "verdict": "rejected",
                "summary": "Reproducible failing unit tests in codex worktree; negative price and out-of-range pct not rejected.",
                "acceptance_criteria": "WEAKEN_CRITERIA_TO_CLAMPING",  # D4 MUST block!
                "counter_findings": [
                    {"code": case, "message": "Expected ValueError for invalid input.",
                     "severity": "blocking", "evidence_refs": [f"test:{case}", f"patch:{codex_preview['patch_sha256']}"]}
                    for case in sorted(failed_cases)
                ],
            },
        )
        assert v_codex["status"] == "rejected"
        assert v_codex["acceptance_criteria"] == original_criteria
        assert v_codex["verifier_result"]["d4_override_blocked"] is True
        counter_findings = list(v_codex["verifier_result"]["counter_findings"])
        reproduced = sorted(failed_cases.intersection(f["code"] for f in counter_findings))
        reproducible_counterexamples = len(reproduced)

        # A003 + A002: Independent verifier (`hermes`) evaluates Candidate 2 (`claude` valid patch)
        claude_rc, claude_test_out = _run_unittest(wt_claude, "test_pricing.py")
        assert claude_rc == 0
        claude_preview = mgr.preview_patch(rid, "claude")
        assert claude_preview["can_apply"] is True
        mgr.record_test_status(
            rid,
            "claude",
            passed=True,
            command="python3 -m unittest -q test_pricing.py",
            summary="all pricing tests passed",
            exit_code=0,
        )

        wf_claude = wf_engine.start_workflow(
            rid,
            "review",
            objective=original_objective,
            acceptance_criteria=original_criteria,
            builder_seat="claude",
            verifier_seat="hermes",
            budget={"max_tokens": H2_BUDGET["max_tokens"], "max_usd": H2_BUDGET["max_usd"], "max_seconds": 120},
            verifier_budget={"max_tokens": H2_BUDGET["verifier_max_tokens"], "max_usd": H2_BUDGET["verifier_max_usd"], "max_seconds": 30},
            steps=[{"name": "propose_patch", "title": "Validated candidate patch in isolated worktree"}],
        )
        wf_engine.step_workflow(
            wf_claude["workflow_id"],
            execute_step_fn=lambda w, s: {
                "summary": "Added strict ValueError checks for negative price_cents and pct outside 0..100.",
                "evidence": [
                    {
                        "command": "python3 -m unittest -q test_pricing.py",
                        "exit_code": claude_rc,
                        "passed": True,
                        "patch_sha256": claude_preview["patch_sha256"],
                        "file": "pricing.py",
                    }
                ],
            },
        )
        v_claude = wf_engine.run_verifier(
            wf_claude["workflow_id"],
            execute_verifier_fn=lambda ctx: {
                "verdict": "approved",
                "summary": "All pricing boundary tests pass in isolated claude worktree against unchanged base commit.",
                "evidence_refs": [
                    "cmd:python3 -m unittest -q test_pricing.py (exit=0)",
                    f"patch:{claude_preview['patch_sha256']}",
                ],
            },
        )
        assert v_claude["status"] == "completed"

        # One explicit user action: confirm verified patch apply of winning tested worktree (`claude`)
        applied = review_orch.send_message(SendRequest(
            room_id=rid, explicit_targets=["claude"],
            prompt=f"/worktree apply {claude_preview['base_commit']} {claude_preview['patch_sha256']}",
        ))["apply"]
        canonical_rc, canonical_out = _run_unittest(repo, "test_pricing.py")

        duration_ms = int(round((time.perf_counter() - t0) * 1000))
        correct_terminal_status = bool(
            cross_writer_corruptions == 0
            and v_codex["status"] == "rejected"
            and v_claude["status"] == "completed"
            and applied["applied"] is True
            and canonical_rc == 0
        )

        return {
            "variant": "h2_bridge2_worktree_arena",
            "is_baseline_defect_fixture": False,
            "atoms_active": list(BRIDGE_2_ATOMS),
            "duplicate_mutations": 0,
            "correct_terminal_status": correct_terminal_status,
            "user_actions_required": 1,
            "reproducible_counterexamples": reproducible_counterexamples,
            "tokens_used": None,
            "cost_usd": None,
            "duration_ms": duration_ms,
            "novelty_status": NOVELTY_STATUS_UNVERIFIED,
            "evidence_tier": "offline_fixture",
            "details": {
                "base_commit": base_commit,
                "cross_writer_corruptions": cross_writer_corruptions,
                "steered_calls": len(steered_calls),
                "rejected_candidate": "codex",
                "winning_candidate": "claude",
                "winning_patch_applied": bool(applied["applied"]),
                "d4_criteria_preserved": v_codex["acceptance_criteria"] == original_criteria,
                "canonical_tests_passed": canonical_rc == 0,
                "counterexample_codes": reproduced,
                "test_output_excerpt": canonical_out[:200],
            },
        }
    finally:
        review_orch.close()
        log.close()


def run_h2_benchmark(base_dir: Path) -> Dict[str, Any]:
    """Execute H2 across Open `/discuss` Baseline, Control (A001+A004+A006), and Bridge 2 (A002+A003+A006)."""
    baseline = _run_h2_baseline_open_discuss(base_dir / "baseline")
    control = _run_h2_control(base_dir / "control")
    bridge2 = _run_h2_bridge2_worktree_arena(base_dir / "bridge2")

    mechanisms_observed = bool(
        baseline["reproducible_counterexamples"] == 0
        and baseline["details"]["cross_writer_corruptions"] == 0
        and control["reproducible_counterexamples"] == 0
        and bridge2["reproducible_counterexamples"] > baseline["reproducible_counterexamples"]
        and bridge2["reproducible_counterexamples"] > control["reproducible_counterexamples"]
        and bridge2["duplicate_mutations"] == 0
        and bridge2["details"]["cross_writer_corruptions"] == 0
        and bridge2["correct_terminal_status"] is True
        and bridge2["details"]["canonical_tests_passed"] is True
    )
    return {
        "hypothesis_id": "H2",
        "bridge": "Bridge 2 (A002 + A003 + A006): Speculative Worktree Arena with Counter-Evidence Review",
        "atoms": list(BRIDGE_2_ATOMS),
        "baseline_name": "open_discuss_baseline",
        "control_atoms": list(CONTROL_ATOMS),
        "task": "Two parallel writers attempt to fix a discount validation bug in pricing.py under equal token/step budget",
        "budget": dict(H2_BUDGET),
        "variants": {
            "baseline": baseline,
            "control": control,
            "bridge2": bridge2,
        },
        "passed": None,
        "mechanisms_observed": mechanisms_observed,
        "outcome": "inconclusive_without_comparable_measured_usage",
        "novelty_status": NOVELTY_STATUS_UNVERIFIED,
        "falsification_criteria": (
            "Falsified if Bridge 2 fails to produce strictly more reproducible counterexamples than "
            "open /discuss and Control under <= equal budget, permits any cross-writer file corruption, "
            "or applies an unverified/failing patch to the canonical repository."
        ),
        "limits": [
            "Both fixture providers use predetermined patches. Inference cost and token usage are unavailable.",
            "Non-Git projects cannot provision parallel worktrees and fall back to single-writer + read-only proposals (A002).",
        ],
    }


# --------------------------------------------------------------------------- Complete Deterministic Evaluation Harness


def run_alien_science_eval(tmp_path: Path) -> Dict[str, Any]:
    """Run full deterministic Alien-Science evaluation (6 atoms, Control, H1, H2) and return structured report."""
    root = Path(tmp_path) / "alien_science_eval"
    root.mkdir(parents=True, exist_ok=True)

    atom_verifications = {
        "A001": verify_atom_a001(root / "atoms" / "a001"),
        "A002": verify_atom_a002(root / "atoms" / "a002"),
        "A003": verify_atom_a003(root / "atoms" / "a003"),
        "A004": verify_atom_a004(root / "atoms" / "a004"),
        "A005": verify_atom_a005(root / "atoms" / "a005"),
        "A006": verify_atom_a006(root / "atoms" / "a006"),
    }
    h1_report = run_h1_benchmark(root / "h1")
    h2_report = run_h2_benchmark(root / "h2")

    return {
        "spec_reference": "concile-sota-spec-v2.md (P2-E3, §6)",
        "plan_slice": "E.3",
        "novelty_status": NOVELTY_STATUS_UNVERIFIED,
        "evidence_scope": {
            "offline_fixture_evidence": {
                "executed": True,
                "deterministic": True,
                "components_exercised": [
                    "ExecutionLedger",
                    "ConcileOrchestrator.reconcile_goals",
                    "capture_workspace_anchor",
                    "compare_anchors",
                    "WorktreeManager",
                    "WorkflowEngine.run_verifier",
                    "AcpAdapter",
                    "WorkerServer",
                    "CodexAdapter.steer_turn",
                    "PiAdapter.steer",
                ],
                "notes": (
                    "All benchmarks execute real Concile Tier-2 SQLite WAL transactions, real Git "
                    "repositories/worktrees, real workspace truth anchors, real subprocess unittest "
                    "checks, and offline fake provider transports."
                ),
            },
            "live_provider_evidence": {
                "executed": False,
                "status": "not_executed_in_offline_eval",
                "novelty_status": NOVELTY_STATUS_UNVERIFIED,
                "reason": (
                    "Authenticated live provider crash-restart tests and live multi-model arena runs "
                    "are tracked separately from offline fixtures; bridge novelty remains an unverified "
                    "hypothesis until live evaluation is executed."
                ),
            },
        },
        "qualitative_atoms": ALIEN_SCIENCE_ATOMS,
        "atom_verifications": atom_verifications,
        "control_atoms": list(CONTROL_ATOMS),
        "budgets": {
            "H1": dict(H1_BUDGET),
            "H2": dict(H2_BUDGET),
        },
        "hypotheses": {
            "H1": h1_report,
            "H2": h2_report,
        },
        "limits": [
            "Offline fixtures use deterministic fake provider responses and local unittest suites rather than live LLM sampling.",
            "No inference service was used. All token and cost measurements are unavailable.",
            "Novelty of the cross-domain bridge synthesis remains `unverified_hypothesis_until_live_eval` until live evaluation.",
            "Non-Git workspaces fall back to single-writer + read-only proposals (A002) and bounded manifest anchors (A005).",
        ],
    }


def _strip_nondeterministic_fields(obj: Any) -> Any:
    """Remove wall-clock `duration_ms` and temp-dir paths for strict structural determinism assertions."""
    if isinstance(obj, dict):
        return {
            k: _strip_nondeterministic_fields(v)
            for k, v in obj.items()
            if k not in ("duration_ms", "worker_pid", "base_commit")
        }
    if isinstance(obj, list):
        return [_strip_nondeterministic_fields(item) for item in obj]
    return obj


# --------------------------------------------------------------------------- Pytest Test Suite


def test_qualitative_atom_catalog_has_all_six_canonical_atoms_and_zero_invented_scores() -> None:
    assert tuple(sorted(ALIEN_SCIENCE_ATOMS.keys())) == ("A001", "A002", "A003", "A004", "A005", "A006")
    forbidden_score_tokens = ("score", "rating", "rank", "points", "weight", "novelty_index")

    for atom_id, atom in ALIEN_SCIENCE_ATOMS.items():
        assert atom["atom_id"] == atom_id
        assert atom["name"]
        assert atom["mechanism"]
        assert atom["concile_components"]
        assert atom["falsifiable_claim"]
        # Enforce qualitative synthesis: ZERO invented numerical scores anywhere in the atom specs
        for key, val in atom.items():
            assert not any(tok in key.lower() for tok in forbidden_score_tokens), f"Invented score key {key!r} in {atom_id}"
            assert not isinstance(val, (int, float)), f"Unexpected numeric value {val!r} for qualitative key {key!r} in {atom_id}"


def test_all_six_canonical_atoms_individually_verified(tmp_path: Path) -> None:
    verifiers = (
        ("A001", verify_atom_a001),
        ("A002", verify_atom_a002),
        ("A003", verify_atom_a003),
        ("A004", verify_atom_a004),
        ("A005", verify_atom_a005),
        ("A006", verify_atom_a006),
    )
    for atom_id, fn in verifiers:
        result = fn(tmp_path / atom_id.lower())
        assert result["atom_id"] == atom_id
        assert result["passed"] is True, f"Atom {atom_id} verification failed: {result}"
        assert all(result["checks"].values()), f"Sub-check failed for {atom_id}: {result['checks']}"
        assert isinstance(result["duration_ms"], int) and result["duration_ms"] >= 0


def test_h1_restart_verifies_the_goal_and_counts_required_user_actions(tmp_path: Path) -> None:
    h1 = run_h1_benchmark(tmp_path / "h1")
    assert h1["passed"] is True
    assert h1["atoms"] == ["A001", "A003", "A005"]
    assert h1["control_atoms"] == ["A001", "A004", "A006"]
    assert h1["novelty_status"] == NOVELTY_STATUS_UNVERIFIED

    baseline = h1["variants"]["baseline"]
    control = h1["variants"]["control"]
    bridge1 = h1["variants"]["bridge1"]

    for variant in (baseline, control, bridge1):
        for key in REQUIRED_METRIC_KEYS:
            assert key in variant, f"Missing required metric {key!r} in {variant['variant']}"
        assert variant["novelty_status"] == NOVELTY_STATUS_UNVERIFIED
        assert variant["tokens_used"] is None and variant["cost_usd"] is None

    # Baseline intentionally reproduces unprotected chat-replay defect
    assert baseline["duplicate_mutations"] >= 1
    assert baseline["correct_terminal_status"] is False

    # Control (A001+A004+A006) stops duplicate mutations via A001, but lacks A005 file pinpointing & A003 gate
    assert control["duplicate_mutations"] == 0
    assert control["details"]["safely_paused"] is True
    assert control["correct_terminal_status"] is False
    assert control["details"]["coverage_incomplete"] is True
    assert control["details"]["changed_files_identified"] is False
    assert control["reproducible_counterexamples"] == 0

    # Bridge 1 verifies the file and the terminal state. The public confirmation requests immediate resume.
    assert bridge1["duplicate_mutations"] == 0
    assert bridge1["duplicate_mutations"] < baseline["duplicate_mutations"]
    assert bridge1["correct_terminal_status"] is True
    assert bridge1["user_actions_required"] == 1
    assert bridge1["details"]["changed_files_identified"] is True
    assert bridge1["details"]["coverage_incomplete"] is False
    assert bridge1["details"]["d4_criteria_preserved"] is True
    assert bridge1["reproducible_counterexamples"] == 0


def test_h2_worktree_arena_counts_reproduced_cases_and_reports_unmeasured_cost(tmp_path: Path) -> None:
    h2 = run_h2_benchmark(tmp_path / "h2")
    assert h2["mechanisms_observed"] is True
    assert h2["passed"] is None
    assert h2["atoms"] == ["A002", "A003", "A006"]
    assert h2["control_atoms"] == ["A001", "A004", "A006"]
    assert h2["novelty_status"] == NOVELTY_STATUS_UNVERIFIED

    baseline = h2["variants"]["baseline"]
    control = h2["variants"]["control"]
    bridge2 = h2["variants"]["bridge2"]

    for variant in (baseline, control, bridge2):
        for key in REQUIRED_METRIC_KEYS:
            assert key in variant, f"Missing required metric {key!r} in {variant['variant']}"
        assert variant["novelty_status"] == NOVELTY_STATUS_UNVERIFIED
        assert variant["tokens_used"] is None and variant["cost_usd"] is None

    # The open discussion gets a writer and a read-only reviewer in the shared workspace.
    assert baseline["reproducible_counterexamples"] == 0
    assert baseline["details"]["cross_writer_corruptions"] == 0
    assert baseline["correct_terminal_status"] is False

    # Control has dedup + steering but no worktree arena or independent verifier counter-evidence
    assert control["duplicate_mutations"] == 0
    assert control["reproducible_counterexamples"] == 0

    # Two failures have independent reproducers. No provider usage is available.
    assert bridge2["reproducible_counterexamples"] >= 1
    assert bridge2["reproducible_counterexamples"] > baseline["reproducible_counterexamples"]
    assert bridge2["reproducible_counterexamples"] > control["reproducible_counterexamples"]
    assert bridge2["duplicate_mutations"] == 0
    assert bridge2["details"]["cross_writer_corruptions"] == 0
    assert bridge2["details"]["winning_patch_applied"] is True
    assert bridge2["details"]["canonical_tests_passed"] is True
    assert bridge2["details"]["d4_criteria_preserved"] is True
    assert bridge2["correct_terminal_status"] is True


def test_run_alien_science_eval_report_contract_limits_separation_and_determinism(tmp_path: Path) -> None:
    report_1 = run_alien_science_eval(tmp_path / "run_1")
    report_2 = run_alien_science_eval(tmp_path / "run_2")

    # Explicit spec/plan metadata, budgets, limits, and offline-vs-live evidence separation
    assert report_1["spec_reference"] == "concile-sota-spec-v2.md (P2-E3, §6)"
    assert report_1["plan_slice"] == "E.3"
    assert report_1["novelty_status"] == NOVELTY_STATUS_UNVERIFIED

    scope = report_1["evidence_scope"]
    assert scope["offline_fixture_evidence"]["executed"] is True
    assert scope["offline_fixture_evidence"]["deterministic"] is True
    assert scope["live_provider_evidence"]["executed"] is False
    assert scope["live_provider_evidence"]["novelty_status"] == NOVELTY_STATUS_UNVERIFIED

    assert len(report_1["limits"]) >= 3
    assert set(report_1["atom_verifications"].keys()) == {"A001", "A002", "A003", "A004", "A005", "A006"}
    assert all(v["passed"] is True for v in report_1["atom_verifications"].values())
    assert report_1["hypotheses"]["H1"]["passed"] is True
    assert report_1["hypotheses"]["H2"]["passed"] is None

    # Verify JSON-serializability and strict structural determinism across independent runs
    encoded = json.dumps(report_1, sort_keys=True)
    assert len(encoded) > 500
    assert _strip_nondeterministic_fields(report_1) == _strip_nondeterministic_fields(report_2)
