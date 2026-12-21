"""Durable /goal control and startup goal reconciliation (`GoalService`, plan task 4D)."""

from __future__ import annotations

import contextlib
import os
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

from concile.codex_recovery import (
    ACTIVE_TURN_STATES,
    goal_turn_lineage,
    read_codex_turn_pages,
    validate_turn_history,
)
from concile.execution_ledger import (
    DRAIN_BLOCKING_GOAL_STATUSES,
    LeaseConflictError,
    StaleInteractionError,
    TERMINAL_GOAL_STATUSES,
    goal_objective_matches,
    seat_lease_key,
    session_lease_key,
)
from concile.i18n import keyed_error, t
from concile.ledger_common import check_goal_budget_exhausted, map_codex_goal_status
from concile.log import get_logger
from concile.providers import registry
from concile.providers.registry import Instance
from concile.redaction import normalize_seat_handle, redact_text
from concile.services.ports import Instances, RoomStopper
from concile.services.runtime import RunRegistry, effective_locale
from concile.workspace_evidence import capture_workspace_anchor, compare_anchors

logger = get_logger(__name__)


class GoalService:
    """Durable /goal control, native goal observation/reattach, lease reclaim checks and goal reconciliation."""

    def __init__(self, log: Any, *, ledger: Any, runs: RunRegistry, owner_id: str, instances: Instances,
                 rooms: RoomStopper, lifecycle_enabled: bool) -> None:
        self.log = log
        self.ledger = ledger
        self._runs = runs
        self._owner_id = owner_id
        self._instances = instances
        self._rooms = rooms
        self.lifecycle_enabled = bool(lifecycle_enabled)  # durable `/goal` lifecycle (create, control, resume)
        self.reconcile_lock = threading.RLock()  # serializes reconciliation and the orchestrator's close()

    def wait_for_seat_idle(self, room_id: str, seat_handle: str, *, timeout: float = 1.5) -> bool:
        """Wait briefly for an active local seat turn to reach terminal state after Stop (I10)."""
        run_key = f"{room_id}:{normalize_seat_handle(seat_handle)}"
        deadline = time.monotonic() + max(0.05, float(timeout))
        while True:
            with self._runs.lock:
                active = self._runs.active_seats.get(run_key)
            if active is None:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.04)

    def can_safely_reclaim_expired_lease(self, key: str) -> bool:
        """Allow reclaiming an expired non-goal lease ONLY when prior owner PID is dead and no open run/attempt exists (I6)."""
        cur = self.ledger.get_lease(key)
        if cur is None or float(cur["expires_at"]) > time.time():
            return False
        if cur.get("attempt_id"):
            att = self.ledger.get_attempt(str(cur["attempt_id"]))
            if att is None or att.get("status") in ("reserved", "running", "outcome_unknown"):
                return False
        owner_pid = int(cur.get("owner_pid") or 0)
        if owner_pid > 0 and owner_pid != os.getpid() and self.log._pid_alive(owner_pid):
            return False
        run_id = str(cur.get("run_id") or "")
        if run_id:
            with self._runs.lock:
                if run_id in self._runs.inflight_runs:
                    return False
            run_row = self.log.get_run(run_id)
            if run_row is not None and run_row.get("status") == "running":
                return False
        return True

    def session_instance(self, seat):
        # Only a profile CLI (`seat_profiles`) uses the seat's profile; other seats share one backend per instance.
        if self._instances.seat_has(seat, lambda caps: caps.seat_profiles):
            return seat.get("profile") or "default"
        return "default" if registry.is_default_instance(self._instances.seat_instance_id(seat)) else self._instances.seat_instance_id(seat)

    def thread_goal_api(self, name: str) -> Any:
        """Adapter of the instance `name` when it keeps native thread-bound goals (`native_goal == "thread_api"`)."""
        inst = self._instances.instance(str(name or ""))
        return inst.adapter if isinstance(inst, Instance) and inst.capabilities.native_goal == "thread_api" else None

    def goal_resumes_natively(self, provider: str) -> bool:
        """The goal's provider keeps native goal state (`native_goal != "none"`), so `/goal resume` continues it."""
        inst = self._instances.instance(provider)
        return isinstance(inst, Instance) and inst.capabilities.native_goal != "none"

    def _default_thread_goal_api(self) -> Any:
        inst = next(iter(self._instances.default_instances_with(lambda caps: caps.native_goal == "thread_api")), None)
        return inst.adapter if inst is not None else None

    def _goal_budget_locked(self, seat: Dict[str, Any]) -> bool:
        """A durable goal without native goal state runs as one long native command: no budget change while active."""
        caps = self._instances.seat_caps(seat)
        return caps is not None and caps.durable_goal and caps.native_goal == "none"

    def seat_thread_goal_api(self, seat: Dict[str, Any]) -> Any:
        inst = self._instances.seat_instance(seat)
        return inst.adapter if isinstance(inst, Instance) and inst.capabilities.native_goal == "thread_api" else None

    @contextlib.contextmanager
    def goal_control_fences(self, goal, seat, thread_id, *, allow_active=False):
        if allow_active:
            with self._runs.lock:
                active = self._runs.active_seats.get(f"{goal['room_id']}:{seat['handle']}")
            if active is not None and active.get("control_lock") is not None:
                with active["control_lock"]:
                    seat_key = seat_lease_key(goal["room_id"], seat["handle"])
                    seat_lease = self.ledger.get_lease(seat_key)
                    if seat_lease and seat_lease["run_id"] == active["run_id"] and seat_lease["owner_id"] == self._owner_id:
                        attempt = self.ledger.get_attempt(seat_lease["attempt_id"]) if seat_lease["attempt_id"] else None
                        session_key = session_lease_key(goal["provider"], self.session_instance(seat), thread_id) if thread_id else ""
                        session = self.ledger.get_lease(session_key) if session_key else None
                        if (not attempt or attempt["goal_id"] != goal["goal_id"] or not session
                                or session["run_id"] != active["run_id"] or session["owner_id"] != self._owner_id):
                            raise keyed_error(LeaseConflictError, "goal.lease_not_owned")
                        fence = (seat_key, self._owner_id, seat_lease["generation"])
                        self.ledger.assert_fence(fence)
                        self.ledger.assert_fence((session_key, self._owner_id, session["generation"]))
                        yield fence
                        return
        # A unique operation identity keeps concurrent controls in one worker
        # from being treated as renewals of each other.
        owner = "ctrl_" + uuid.uuid4().hex
        scope = dict(room_id=goal["room_id"], seat_handle=seat["handle"], owner_id=owner,
                     owner_pid=os.getpid(), ttl_seconds=45.0, control_goal_id=goal["goal_id"])
        reservations = []
        try:
            reservations.append(self.ledger.acquire_seat_lease(**scope))
            if thread_id:
                reservations.append(self.ledger.bind_session_lease(
                    provider=goal["provider"], profile_or_instance=self.session_instance(seat),
                    external_thread_id=thread_id, **scope,
                ))
            yield (reservations[0]["lease_key"], owner, reservations[0]["generation"])
        finally:
            for lease in reversed(reservations):
                self.ledger.release_lease(lease["lease_key"], owner, lease["generation"])

    def _same_codex_goal(self, goal, native):
        tid = goal["external_thread_id"]
        same_scope = (native.get("threadId", tid) == tid
                      and ("objective" not in native or goal_objective_matches(goal, native["objective"])))
        if goal["provider_goal_id"]:
            same_goal = same_scope and (native.get("id") or native.get("goalId")) == goal["provider_goal_id"]
            if goal["provider_goal_created_at"] is not None:
                same_goal = same_goal and native.get("createdAt") == goal["provider_goal_created_at"]
        else:
            # Codex app-server v2 has no separate goal ID. Compare its generation
            # from the acknowledged goal/set, or a previously journaled daemon attempt.
            generation = goal["provider_goal_created_at"]
            if generation is None:
                attempt = self.ledger.latest_attempt(goal["goal_id"]) or {}
                if attempt.get("external_thread_id") == tid:
                    generation = attempt["external_effects"].get("daemon_goal_created_at")
            same_goal = (native.get("threadId") == tid and goal_objective_matches(goal, native.get("objective"))
                         and type(generation) is int and generation > 0
                         and type(native.get("createdAt")) is int and native["createdAt"] == generation)
        return same_goal

    def observe_codex_goal_status(self, goal: Dict[str, Any]) -> Dict[str, Any]:
        """Apply a read-only provider sample to its bound goal and ledger revision."""
        tid = goal["external_thread_id"]
        if ((goal_api := self.thread_goal_api(goal["provider"])) is None or not tid or goal["status"] in TERMINAL_GOAL_STATUSES
                or goal["status"] in {"clear_requested", "pause_requested", "needs_reconcile"}):
            return goal
        try:
            native = goal_api.get_goal(tid).get("goal")
        except Exception:
            logger.debug("Codex goal status lookup failed; keeping the ledger state", exc_info=True)
            return self.ledger.get_goal(goal["goal_id"]) or goal
        if not isinstance(native, dict):
            return self.ledger.get_goal(goal["goal_id"]) or goal
        mapped = map_codex_goal_status(str(native.get("status") or ""))
        if mapped and self._same_codex_goal(goal, native):
            used_tokens, used_seconds = native.get("tokensUsed"), native.get("timeUsedSeconds")
            tok_delta = max(0, used_tokens - goal["used_tokens"]) if type(used_tokens) is int else 0
            sec_delta = max(0, used_seconds - goal["used_seconds"]) if type(used_seconds) is int else 0
            if mapped != goal["status"] or tok_delta or sec_delta:
                try:
                    sampled = self.ledger.transition_goal(
                        goal["goal_id"], status=mapped, used_tokens_delta=tok_delta, used_seconds_delta=sec_delta,
                        expected_revision=goal["revision"], status_probe=True,
                    )
                    if sampled["revision"] == goal["revision"]:
                        # The running attempt owns the commit. Show live progress without
                        # booking the same usage in its eventual completion transaction.
                        sampled["native_observation"] = {
                            "status": mapped, "used_tokens": goal["used_tokens"] + tok_delta,
                            "used_seconds": goal["used_seconds"] + sec_delta,
                        }
                    return sampled
                except StaleInteractionError:
                    logger.debug("goal changed concurrently while sampling its Codex status", exc_info=True)  # A concurrent writer owns the newer revision.
        return self.ledger.get_goal(goal["goal_id"]) or goal

    def handle_goal_control(
        self,
        *,
        room_id: str,
        target_seat: Dict[str, Any],
        parsed_slash: Any,
        run_locale: str,
        client_request_id: str = "",
    ) -> Dict[str, Any]:
        handle = target_seat["handle"]
        goal_api = self.seat_thread_goal_api(target_seat)  # native thread-bound goals (`native_goal == "thread_api"`)
        action = parsed_slash.action
        sess = self.log.get_seat_session(room_id, handle) or {}
        open_goal = self.ledger.get_active_seat_goal(room_id, handle)
        if open_goal is None and action == "status":
            all_goals = self.ledger.list_goals(room_id, seat_handle=handle, open_only=False, limit=1)
            open_goal = all_goals[0] if all_goals else None

        if open_goal is None:
            raise ValueError(t("goal.none_found", run_locale, seat=f"@{handle}"))

        gid = open_goal["goal_id"]
        tid = str(open_goal.get("external_thread_id") or sess.get("external_thread_id") or "")

        if action == "status":
            if goal_api is not None:
                open_goal = self.observe_codex_goal_status(open_goal)
            observed = open_goal.get("native_observation") or open_goal
            note = t(
                "goal.status_note",
                run_locale,
                seat=f"@{handle}",
                goal_id=gid,
                status=observed["status"],
                objective=open_goal["objective"],
                tokens=observed["used_tokens"],
                seconds=observed["used_seconds"],
            )
            ev = self.log.append_event(
                room_id,
                author_seat="user",
                kind="system_note",
                content=note,
                target_seats=[handle],
                metadata={"goal_id": gid, "goal_control": "status", "goal_status": open_goal["status"],
                          **({"native_observation": observed} if "native_observation" in open_goal else {})},
            )
            return {
                "run_id": "",
                "round_id": "",
                "room_id": room_id,
                "targets": [handle],
                "goal_id": gid,
                "goal": open_goal,
                "question_event_id": ev["event_id"],
                "run": None,
            }

        if open_goal["status"] == "needs_reconcile":
            raise ValueError(t("goal.needs_reconcile", run_locale, goal_id=gid))
        if tid:
            bound = self.ledger.get_lease(session_lease_key(str(target_seat.get("provider") or ""), self.session_instance(target_seat), tid))
            if bound and (bound["room_id"], bound["seat_handle"]) != (room_id, handle):
                raise keyed_error(LeaseConflictError, "goal.lease_conflict")

        if action == "budget":
            if self._goal_budget_locked(target_seat) and open_goal["status"] == "active":
                raise ValueError(t("goal.unsupported_provider", run_locale, subcommand="budget", seat=f"@{handle}",
                                   provider=str(target_seat.get("provider") or "")))
            bud = dict(parsed_slash.budget or {})
            bt = bud.get("tokens")
            bu = bud.get("usd")
            bs = bud.get("seconds")
            set_goal_fn = getattr(goal_api, "set_goal", None)
            with self.goal_control_fences(open_goal, target_seat, tid, allow_active=goal_api is not None) as fence:
                if goal_api is not None and tid and bt is not None:
                    if not callable(set_goal_fn):
                        raise keyed_error(ValueError, "goal.budget_unsupported")
                    set_goal_fn(tid, token_budget=int(bt), origin="user")
                checkpoint = dict(open_goal["checkpoint"])
                if bu is not None:
                    checkpoint.pop("cost_uncertain", None)
                updated = self.ledger.transition_goal(
                    gid, budget_tokens=bt, budget_usd=bu, budget_seconds=bs, fence=fence, checkpoint=checkpoint,
                )
            if updated["status"] == "budget_limited":
                exhausted, _ = check_goal_budget_exhausted(updated)
                if not exhausted:
                    updated = self.ledger.transition_goal(gid, status="paused")
            detail = ", ".join(f"{k}={v}" for k, v in bud.items())
            ev = self.log.append_event(
                room_id,
                author_seat="user",
                kind="system_note",
                content=t("goal.budget_note", run_locale, seat=f"@{handle}", goal_id=gid, detail=detail),
                target_seats=[handle],
                metadata={"goal_id": gid, "goal_control": "budget", "budget": bud},
            )
            return {
                "run_id": "",
                "round_id": "",
                "room_id": room_id,
                "targets": [handle],
                "goal_id": gid,
                "goal": updated,
                "question_event_id": ev["event_id"],
                "run": None,
            }

        if action == "pause":
            self.ledger.transition_goal(gid, status="pause_requested", expected_revision=open_goal["revision"])
            self._rooms.stop_room_run(room_id, seat_handles=[handle])
            stopped_ok = self.wait_for_seat_idle(room_id, handle, timeout=1.5)
            if not stopped_ok:
                raise keyed_error(RuntimeError, "goal.pause_turn_running", goal=gid, seat=handle)
            with self.goal_control_fences(open_goal, target_seat, tid) as fence:
                if goal_api is not None and tid:
                    set_goal_fn = getattr(goal_api, "set_goal", None)
                    if not callable(set_goal_fn):
                        raise keyed_error(RuntimeError, "goal.pause_unsupported", seat=handle)
                    set_goal_fn(tid, status="paused", origin="user")
                paused = self.ledger.transition_goal(gid, status="paused", fence=fence)
            ev = self.log.append_event(
                room_id,
                author_seat="user",
                kind="system_note",
                content=t("goal.paused_note", run_locale, seat=f"@{handle}", goal_id=gid, status=paused["status"]),
                target_seats=[handle],
                metadata={"goal_id": gid, "goal_control": "pause", "goal_status": paused["status"]},
            )
            return {
                "run_id": "",
                "round_id": "",
                "room_id": room_id,
                "targets": [handle],
                "goal_id": gid,
                "goal": paused,
                "question_event_id": ev["event_id"],
                "run": None,
            }

        if action == "clear":
            self.ledger.transition_goal(gid, status="clear_requested", expected_revision=open_goal["revision"])
            self._rooms.stop_room_run(room_id, seat_handles=[handle])
            stopped_ok = self.wait_for_seat_idle(room_id, handle, timeout=1.5)
            if not stopped_ok:
                # I10: Never mark `cancelled` while active turn termination is unconfirmed!
                raise keyed_error(RuntimeError, "goal.clear_turn_running", goal=gid, seat=handle)
            with self.goal_control_fences(open_goal, target_seat, tid) as fence:
                if goal_api is not None and tid:
                    clear_goal_fn = getattr(goal_api, "clear_goal", None)
                    if not callable(clear_goal_fn):
                        # I10: Missing provider `clear_goal` capability keeps goal visibly `clear_requested`!
                        raise keyed_error(RuntimeError, "goal.clear_unsupported", goal=gid, seat=handle)
                    prior = self.ledger.latest_attempt(gid)
                    if (prior and prior["status"] == "outcome_unknown"
                            and not self.prior_turn_stopped(self.probe_codex_readonly(tid, prior, goal_api=goal_api), prior)):
                        raise keyed_error(LeaseConflictError, "goal.clear_prior_turn_running")
                    # If clear RPC fails or loses ACK, goal stays visibly `clear_requested` (P0-A1 / I10)!
                    clear_goal_fn(tid)
                self.ledger.cancel_pending_interactions(goal_id=gid)
                cleared = self.ledger.transition_goal(gid, status="cancelled", fence=fence)
            ev = self.log.append_event(
                room_id,
                author_seat="user",
                kind="system_note",
                content=t("goal.cleared_note", run_locale, seat=f"@{handle}", goal_id=gid, status=cleared["status"]),
                target_seats=[handle],
                metadata={"goal_id": gid, "goal_control": "clear", "goal_status": cleared["status"]},
            )
            return {
                "run_id": "",
                "round_id": "",
                "room_id": room_id,
                "targets": [handle],
                "goal_id": gid,
                "goal": cleared,
                "question_event_id": ev["event_id"],
                "run": None,
            }

        raise ValueError(f"Unsupported goal control action: {action!r}")

    def ensure_reconcile_interaction(
        self,
        *,
        room_id: str,
        goal: Dict[str, Any],
        attempt: Optional[Dict[str, Any]],
        diff: Dict[str, Any],
        reason: str,
    ) -> Dict[str, Any]:
        """Create or deduplicate a versioned `reconcile_confirm` pending interaction (P0-B5)."""
        gid = goal["goal_id"]
        att_id = str((attempt or {}).get("attempt_id") or "")
        run_id = str((attempt or {}).get("run_id") or "")
        anchor_hash = str(diff.get("after_hash") or "")
        goal_rev = int(goal["revision"])

        existing = [
            it
            for it in self.ledger.list_pending_interactions(room_id, goal_id=gid)
            if it.get("kind") == "reconcile_confirm"
        ]
        for it in existing:
            sc = it.get("scope") or {}
            if (
                int(sc.get("goal_revision") or -1) == goal_rev
                and str(sc.get("attempt_id") or "") == att_id
                and str(sc.get("workspace_anchor_hash") or "") == anchor_hash
            ):
                return it
        if existing:
            self.ledger.cancel_pending_interactions(room_id=room_id, goal_id=gid)

        payload = {
            "goal_id": gid,
            "seat_handle": goal["seat_handle"],
            "objective": goal["objective"],
            "attempt_id": att_id,
            "reason": redact_text(str(reason or diff.get("summary") or "Outcome unknown after interruption")),
            "summary": str(diff.get("summary") or ""),
            "changed_files": list(diff.get("changed_files") or [])[:50],
            "untracked_changed": list(diff.get("untracked_changed") or [])[:50],
            "head_changed": bool(diff.get("head_changed")),
            "coverage_incomplete": bool(diff.get("coverage_incomplete")),
            "external_effects_present": bool(diff.get("external_effects_present")),
            "before_anchor_hash": str(diff.get("before_hash") or ""),
            "after_anchor_hash": anchor_hash,
            "options": ["resume_from_checkpoint", "discard_goal"],
        }
        scope = {
            "goal_id": gid,
            "goal_revision": goal_rev,
            "attempt_id": att_id,
            "workspace_anchor_hash": anchor_hash,
        }
        return self.ledger.create_interaction(
            room_id=room_id,
            seat_handle=goal["seat_handle"],
            kind="reconcile_confirm",
            payload=payload,
            scope=scope,
            run_id=run_id,
            goal_id=gid,
            ttl_seconds=86_400.0,
        )

    def probe_codex_readonly(self, thread_id: str, attempt=None, *, goal_api: Any = None) -> Dict[str, Any]:
        """Stage-1 read-only thread-goal probes (`thread/read`, `thread/goal/get`, `thread/turns/list`) on `goal_api`."""
        out: Dict[str, Any] = {"probed": False, "turns_observed": False, "goal_observed": False, "thread": None,
                               "goal": None, "turns": [], "active_turn_id": "", "latest_turn_status": "", "error": ""}
        if not thread_id:
            return out
        goal_api = goal_api if goal_api is not None else self._default_thread_goal_api()
        read_fn = getattr(goal_api, "read_thread", None)
        get_goal_fn = getattr(goal_api, "get_goal", None)
        list_turns_fn = getattr(goal_api, "list_turns", None)
        if not (callable(read_fn) or callable(get_goal_fn)):
            return out
        out["probed"] = True
        try:
            embedded = None
            if callable(read_fn):
                res = read_fn(thread_id, include_turns=True)
                thread = res.get("thread", res) if isinstance(res, dict) else None
                if not isinstance(thread, dict) or thread.get("id") != thread_id:
                    raise ValueError("Codex thread identity did not match the requested history.")
                out["thread"] = thread
                embedded = thread.get("turns")
                if embedded is not None and not isinstance(embedded, list):
                    raise ValueError("Invalid embedded Codex turn list.")
            if callable(read_fn) or callable(list_turns_fn):
                turns = validate_turn_history(embedded) if embedded else []
                anchor = (attempt or {}).get("external_turn_id")
                if not turns or (anchor and all(t["id"] != anchor for t in turns)):
                    listed = read_codex_turn_pages(list_turns_fn, thread_id)
                    if turns:
                        def identities(items):
                            return [(t["id"], str(t["status"]).lower(), t.get("rootTurnId")) for t in items]

                        if identities(listed[-len(turns):]) != identities(turns):
                            raise ValueError("Embedded and listed Codex turns disagree.")
                    turns = listed
                if anchor and all(t["id"] != anchor for t in turns):
                    raise ValueError("Codex history does not contain the journaled turn.")
                out["turns"], out["turns_observed"] = turns, True
                if turns:
                    latest = turns[-1]
                    out["latest_turn_status"] = str(latest["status"]).lower()
                    if out["latest_turn_status"] in ACTIVE_TURN_STATES:
                        out["active_turn_id"] = latest["id"]
        except Exception as exc:
            logger.debug("Codex turn history probe failed", exc_info=True)
            out["error"] = redact_text(str(exc)) or "Codex turn history could not be verified."
        try:
            if callable(get_goal_fn):
                gres = get_goal_fn(thread_id)
                if not isinstance(gres, dict) or "goal" not in gres:
                    raise ValueError("Invalid Codex goal observation.")
                remote_goal = gres["goal"]
                if remote_goal is not None and (not isinstance(remote_goal, dict)
                                                or remote_goal.get("threadId", thread_id) != thread_id):
                    raise ValueError("The observed Codex goal belongs to another thread.")
                out["goal_observed"], out["goal"] = True, remote_goal
        except Exception as exc:
            logger.debug("Codex goal probe failed", exc_info=True)
            out["error"] = out["error"] or redact_text(str(exc)) or "Codex goal could not be observed."
        return out

    @staticmethod
    def prior_turn_stopped(probe, attempt):
        if not probe.get("turns_observed") or probe.get("error"):
            return False
        turns = probe.get("turns") or []
        if not turns and (attempt or {}).get("external_effects", {}).get("mutating_sent"):
            return False
        terminal = {"completed", "failed", "interrupted", "cancelled", "canceled"}
        if any(not isinstance(turn, dict) or str(turn.get("status") or "").lower() not in terminal for turn in turns):
            return False
        prior_turn = str((attempt or {}).get("external_turn_id") or "")
        return not prior_turn or any(turn.get("id") == prior_turn for turn in turns)

    def recover(self) -> None:
        """Goal part of start-up recovery (`LifecycleService.recover_before_dispatch`): stale interactions, dedup, goals."""
        self.ledger.cancel_interactive_interactions()
        self.ledger.cleanup_expired_dedup()
        self.reconcile_goals()

    def reconcile_goals(self, room_id: Optional[str] = None, *, auto_reap: bool = True) -> Dict[str, Any]:
        """Run 4-stage crash reconciliation for orphaned/interrupted goals (Spec v2 P0-B4, P0-B5, R4, R5).

        Never blindly replays mutating turns, falls back to `codex exec`, or switches providers.
        """
        with self.reconcile_lock:
            return self._reconcile_goals(room_id, auto_reap)

    def _reconcile_control_request(self, goal: Dict[str, Any], att: Optional[Dict[str, Any]], tid: str) -> List[Dict[str, Any]]:
        """Confirm an interrupted `clear_requested` / `pause_requested`, or report it as still unconfirmed.

        A goal without provider-side state (no `thread_api` driver, or no thread was ever bound) waits for nothing
        but stopped execution, exactly like the live `/goal clear|pause` control: once its seat is idle here and no
        run of the goal is running (`record_orphan_observation` re-checks that atomically), the request is confirmed.
        Before, such a request stayed open forever and, counted as an active goal, blocked `--shutdown`. A goal with
        provider-side state is confirmed only by the provider probe; an unconfirmed request stays visible (I10).
        """
        gid, status = goal["goal_id"], goal["status"]
        clearing = status == "clear_requested"
        target = "cancelled" if clearing else "paused"
        control = "clear" if clearing else "pause"
        goal_api = self.thread_goal_api(goal.get("provider"))
        if goal_api is None or not tid:
            confirmed = self.wait_for_seat_idle(goal["room_id"], str(goal["seat_handle"]), timeout=0.05)
            reason = f"{control}_confirmed_stopped"
        else:
            probe = self.probe_codex_readonly(tid, att, goal_api=goal_api)
            p_goal = probe.get("goal") if isinstance(probe.get("goal"), dict) else None
            provider_done = (
                probe.get("goal_observed") and probe.get("goal") is None if clearing
                else bool(p_goal and str(p_goal.get("status") or "").strip().lower() == "paused"
                          and self._same_codex_goal(goal, p_goal))
            )
            confirmed = bool(provider_done and not probe.get("error") and (not att or self.prior_turn_stopped(probe, att)))
            reason = f"{control}_confirmed"
        if not confirmed:
            # Preserve the visible request — never silently drop an unconfirmed clear or pause!
            return [{"goal_id": gid, "stage": 4, "status": status, "reason": f"{control}_unconfirmed"}]
        if self.ledger.record_orphan_observation(
                goal, att, status=target, report={"stage": 3, "control": reason, "reconciled_at": time.time()}):
            return [{"goal_id": gid, "stage": 3, "status": target, "reason": reason}]
        return []

    def _reconcile_goals(self, room_id, auto_reap):
        reaped_runs = self.log.reap_orphaned_runs() if auto_reap else 0
        open_goals = self.ledger.list_open_goals(room_id=room_id, statuses=DRAIN_BLOCKING_GOAL_STATUSES)
        reconciled: List[Dict[str, Any]] = []
        run_locale = effective_locale(self.log)

        for goal in open_goals:
            gid = goal["goal_id"]
            rid = goal["room_id"]
            status = goal["status"]
            att = self.ledger.latest_attempt(gid)
            att_run_id = str((att or {}).get("run_id") or "")

            # Skip both local and peer-owned live runs.
            with self._runs.lock:
                if att_run_id and att_run_id in self._runs.inflight_runs:
                    continue
            run_row = self.log.get_run(att_run_id) if att_run_id else None
            if run_row and run_row.get("status") == "running":
                continue
            if att and self.ledger.reconcile_unstarted_attempt(goal, att):
                reconciled.append({"goal_id": gid, "stage": 3, "status": "cancelled", "reason": "withdrawn_before_start"})
                continue

            room = self.log.get_room(rid)
            workspace = str((room or {}).get("workspace_path") or "")
            tid = str(goal.get("external_thread_id") or (att or {}).get("external_thread_id") or "")

            # 1) Interrupted control requests (`clear_requested` / `pause_requested`)
            if status in ("clear_requested", "pause_requested"):
                reconciled.extend(self._reconcile_control_request(goal, att, tid))
                continue

            # Only reconcile goals with interrupted/active/needs_reconcile/reserved attempts.
            if status in ("paused", "blocked", "usage_limited", "budget_limited"):
                continue

            # Stage 1: Read-only provider probe + Workspace Truth Anchor comparison
            before_anchor = (att or {}).get("workspace_anchor_before") or {}
            after_anchor = capture_workspace_anchor(str(before_anchor.get("workspace_path") or workspace), prior_anchor=before_anchor or None)
            effects = (att or {}).get("external_effects") or {}
            diff = compare_anchors(before_anchor, after_anchor, external_effects=effects)
            probe = self.probe_codex_readonly(tid, att, goal_api=self.thread_goal_api(goal.get("provider"))) if self.thread_goal_api(goal.get("provider")) is not None and tid else {"probed": False}

            # Stage 3: Proven clean pre-mutation stop / proven strict read-only completion.
            # I11 Recheck: NEVER infer read-only protection from the room's configured `access_mode` or
            # from an attempt lacking explicit persisted enforcement proof across file/shell/MCP paths!
            no_turns_started = bool(
                probe.get("probed")
                and not probe.get("error")
                and probe.get("turns_observed")
                and not probe.get("turns")
                and not effects.get("mutating_sent")
            )
            strict_ro_proven_on_attempt = bool(
                att is not None
                and effects.get("effective_access_mode") == "read-only"
                and effects.get("policy_enforceable") is True
                and effects.get("blocks_file_writes") is True
                and effects.get("blocks_shell") is True
                and effects.get("blocks_mcp_mutations") is True
            )
            clean_readonly_done = bool(
                strict_ro_proven_on_attempt
                and probe.get("probed")
                and probe.get("turns_observed")
                and not probe.get("error")
                and not probe.get("active_turn_id")
                and probe.get("latest_turn_status") == "completed"
                and goal_turn_lineage(probe.get("turns") or [], (att or {}).get("external_turn_id"))
            )
            clean_stage3 = (
                status != "needs_reconcile"
                and (att is None or att.get("status") != "outcome_unknown")
                and not diff["changed"]
                and not diff["coverage_incomplete"]
                and not diff["external_effects_present"]
                and not probe.get("active_turn_id")
                and (no_turns_started or clean_readonly_done)
            )
            if clean_stage3:
                paused = self.ledger.record_orphan_observation(
                    goal, att, status="paused", anchor=after_anchor, report={
                        "stage": 3,
                        "workspace_diff": diff,
                        "provider_probe": {"probed": probe.get("probed"), "latest_turn_status": probe.get("latest_turn_status", "")},
                        "reconciled_at": time.time(),
                    },
                )
                if paused:
                    reconciled.append({"goal_id": gid, "stage": 3, "status": "paused", "reason": "clean_reconcile"})
                continue

            # Stage 4: Unknown write outcome -> fail-closed `needs_reconcile` + versioned `reconcile_confirm`
            # Idempotency guard: if the goal is already `needs_reconcile` with the exact same
            # workspace anchor and an active `reconcile_confirm` preview, do NOT bump `goal.revision`!
            if status == "needs_reconcile" and att is not None:
                prev_after_hash = str((att.get("workspace_anchor_after") or {}).get("anchor_hash") or "")
                cur_after_hash = str(after_anchor.get("anchor_hash") or "")
                if prev_after_hash == cur_after_hash:
                    existing_rec = [
                        it
                        for it in self.ledger.list_pending_interactions(rid, goal_id=gid)
                        if it.get("kind") == "reconcile_confirm"
                        and int((it.get("scope") or {}).get("goal_revision") or -1) == int(goal["revision"])
                        and str((it.get("scope") or {}).get("workspace_anchor_hash") or "") == cur_after_hash
                    ]
                    if existing_rec:
                        reconciled.append(
                            {
                                "goal_id": gid,
                                "stage": 4,
                                "status": "needs_reconcile",
                                "interaction_id": existing_rec[0]["interaction_id"],
                                "reason": "already_needs_reconcile",
                            }
                        )
                        continue

            reason_parts: List[str] = []
            if diff["changed"]:
                reason_parts.append(diff["summary"])
            if diff["coverage_incomplete"]:
                reason_parts.append("Workspace coverage incomplete")
            if diff["external_effects_present"] or effects.get("mutating_sent"):
                reason_parts.append("Write/mutating execution interrupted before verified acknowledgement")
            if probe.get("active_turn_id"):
                reason_parts.append("Provider turn still active and requires reconciliation")
            if not reason_parts:
                reason_parts.append("Interrupted attempt outcome could not be verified as side-effect-free")
            reason_text = "; ".join(reason_parts)

            updated_goal = self.ledger.record_orphan_observation(
                goal, att, status="needs_reconcile", anchor=after_anchor, report={
                    "stage": 4,
                    "reason": reason_text,
                    "workspace_diff": diff,
                    "provider_probe": {
                        "probed": probe.get("probed"),
                        "latest_turn_status": probe.get("latest_turn_status", ""),
                        "active_turn_id": probe.get("active_turn_id", ""),
                        "error": probe.get("error", ""),
                    },
                    "reconciled_at": time.time(),
                },
            )
            if not updated_goal:
                continue
            inter = self.ensure_reconcile_interaction(
                room_id=rid,
                goal=updated_goal,
                attempt=att,
                diff=diff,
                reason=reason_text,
            )
            if status != "needs_reconcile":
                self.log.append_event(
                    rid,
                    author_seat="user",
                    kind="system_note",
                    content=t(
                        "goal.reconcile_needed_note",
                        run_locale,
                        seat=f"@{updated_goal['seat_handle']}",
                        goal_id=gid,
                        summary=diff["summary"],
                    ),
                    target_seats=[updated_goal["seat_handle"]],
                    metadata={
                        "goal_id": gid,
                        "reconcile_confirm": True,
                        "interaction_id": inter["interaction_id"],
                    },
                )
            reconciled.append(
                {
                    "goal_id": gid,
                    "stage": 4,
                    "status": "needs_reconcile",
                    "interaction_id": inter["interaction_id"],
                    "reason": reason_text,
                }
            )

        return {"reaped_runs": reaped_runs, "reconciled": reconciled}
