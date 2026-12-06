"""Durable /goal control and startup goal reconciliation."""

from __future__ import annotations

import contextlib
import os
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
from concile.i18n import t
from concile.redaction import normalize_seat_handle, redact_text
from concile.workspace_evidence import capture_workspace_anchor, compare_anchors
from concile.log import get_logger
from concile.providers import registry
from concile.providers.registry import Instance

logger = get_logger(__name__)

class OrchestratorGoalMixin:
    """Durable /goal control, Codex daemon observation/reattach, and startup goal reconciliation."""

    @staticmethod
    def _map_codex_goal_status(raw_status: str) -> str:
        norm = str(raw_status or "").strip().lower()
        mapping = {
            "active": "active",
            "paused": "paused",
            "blocked": "blocked",
            "usagelimited": "usage_limited",
            "usage_limited": "usage_limited",
            "budgetlimited": "budget_limited",
            "budget_limited": "budget_limited",
            "complete": "completed",
            "completed": "completed",
        }
        return mapping.get(norm, "")

    @staticmethod
    def _check_goal_budget_exhausted(goal: Dict[str, Any]) -> tuple[bool, str]:
        bt = goal.get("budget_tokens")
        if bt is not None and int(goal.get("used_tokens") or 0) >= int(bt):
            return True, f"tokens {int(goal.get('used_tokens') or 0)}/{int(bt)}"
        bu = goal.get("budget_usd")
        if bu is not None and float(goal.get("used_usd") or 0.0) >= float(bu):
            return True, f"usd {float(goal.get('used_usd') or 0.0):.2f}/{float(bu):.2f}"
        bs = goal.get("budget_seconds")
        if bs is not None and int(goal.get("used_seconds") or 0) >= int(bs):
            return True, f"time {int(goal.get('used_seconds') or 0)}s/{int(bs)}s"
        return False, ""

    def _wait_for_seat_idle(self, room_id: str, seat_handle: str, *, timeout: float = 1.5) -> bool:
        """Wait briefly for an active local seat turn to reach terminal state after Stop (I10)."""
        run_key = f"{room_id}:{normalize_seat_handle(seat_handle)}"
        deadline = time.monotonic() + max(0.05, float(timeout))
        while True:
            with self._run_lock:
                active = self._active_seats.get(run_key)
            if active is None:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.04)

    def _can_safely_reclaim_expired_lease(self, key: str) -> bool:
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
            with self._run_lock:
                if run_id in self._inflight_runs:
                    return False
            run_row = self.log.get_run(run_id)
            if run_row is not None and run_row.get("status") == "running":
                return False
        return True

    def _session_instance(self, seat):
        # Only a profile CLI (`seat_profiles`) uses the seat's profile; other seats share one backend per instance.
        if self._seat_has(seat, lambda caps: caps.seat_profiles):
            return seat.get("profile") or "default"
        return "default" if registry.is_default_instance(self._seat_instance_id(seat)) else self._seat_instance_id(seat)

    def _thread_goal_api(self, name: str) -> Any:
        """Adapter of the instance `name` when it keeps native thread-bound goals (`native_goal == "thread_api"`)."""
        inst = self._instance(str(name or ""))
        return inst.adapter if isinstance(inst, Instance) and inst.capabilities.native_goal == "thread_api" else None

    def _goal_resumes_natively(self, provider: str) -> bool:
        """The goal's provider keeps native goal state (`native_goal != "none"`), so `/goal resume` continues it."""
        inst = self._instance(provider)
        return isinstance(inst, Instance) and inst.capabilities.native_goal != "none"

    def _default_thread_goal_api(self) -> Any:
        inst = next(iter(self._default_instances_with(lambda caps: caps.native_goal == "thread_api")), None)
        return inst.adapter if inst is not None else None

    def _goal_budget_locked(self, seat: Dict[str, Any]) -> bool:
        """A durable goal without native goal state runs as one long native command: no budget change while active."""
        caps = self._seat_caps(seat)
        return caps is not None and caps.durable_goal and caps.native_goal == "none"

    def _seat_thread_goal_api(self, seat: Dict[str, Any]) -> Any:
        inst = self._seat_instance(seat)
        return inst.adapter if isinstance(inst, Instance) and inst.capabilities.native_goal == "thread_api" else None

    @contextlib.contextmanager
    def _goal_control_fences(self, goal, seat, thread_id, *, allow_active=False):
        if allow_active:
            with self._run_lock:
                active = self._active_seats.get(f"{goal['room_id']}:{seat['handle']}")
            if active is not None and active.get("control_lock") is not None:
                with active["control_lock"]:
                    seat_key = seat_lease_key(goal["room_id"], seat["handle"])
                    seat_lease = self.ledger.get_lease(seat_key)
                    if seat_lease and seat_lease["run_id"] == active["run_id"] and seat_lease["owner_id"] == self._owner_id:
                        attempt = self.ledger.get_attempt(seat_lease["attempt_id"]) if seat_lease["attempt_id"] else None
                        session_key = session_lease_key(goal["provider"], self._session_instance(seat), thread_id) if thread_id else ""
                        session = self.ledger.get_lease(session_key) if session_key else None
                        if (not attempt or attempt["goal_id"] != goal["goal_id"] or not session
                                or session["run_id"] != active["run_id"] or session["owner_id"] != self._owner_id):
                            raise LeaseConflictError("The active turn does not own both goal control leases.")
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
                    provider=goal["provider"], profile_or_instance=self._session_instance(seat),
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

    def _observe_codex_goal_status(self, goal: Dict[str, Any]) -> Dict[str, Any]:
        """Apply a read-only provider sample to its bound goal and ledger revision."""
        tid = goal["external_thread_id"]
        if ((goal_api := self._thread_goal_api(goal["provider"])) is None or not tid or goal["status"] in TERMINAL_GOAL_STATUSES
                or goal["status"] in {"clear_requested", "pause_requested", "needs_reconcile"}):
            return goal
        try:
            native = goal_api.get_goal(tid).get("goal")
        except Exception:
            logger.debug("Codex goal status lookup failed; keeping the ledger state", exc_info=True)
            return self.ledger.get_goal(goal["goal_id"]) or goal
        if not isinstance(native, dict):
            return self.ledger.get_goal(goal["goal_id"]) or goal
        mapped = self._map_codex_goal_status(str(native.get("status") or ""))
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

    def _handle_goal_control(
        self,
        *,
        room_id: str,
        target_seat: Dict[str, Any],
        parsed_slash: Any,
        run_locale: str,
        client_request_id: str = "",
    ) -> Dict[str, Any]:
        handle = target_seat["handle"]
        goal_api = self._seat_thread_goal_api(target_seat)  # native thread-bound goals (`native_goal == "thread_api"`)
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
                open_goal = self._observe_codex_goal_status(open_goal)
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
            bound = self.ledger.get_lease(session_lease_key(str(target_seat.get("provider") or ""), self._session_instance(target_seat), tid))
            if bound and (bound["room_id"], bound["seat_handle"]) != (room_id, handle):
                raise LeaseConflictError("Goal control conflicts with another seat's session lease.")

        if action == "budget":
            if self._goal_budget_locked(target_seat) and open_goal["status"] == "active":
                raise ValueError(t("goal.unsupported_provider", run_locale, subcommand="budget", seat=f"@{handle}",
                                   provider=str(target_seat.get("provider") or "")))
            bud = dict(parsed_slash.budget or {})
            bt = bud.get("tokens")
            bu = bud.get("usd")
            bs = bud.get("seconds")
            set_goal_fn = getattr(goal_api, "set_goal", None)
            with self._goal_control_fences(open_goal, target_seat, tid, allow_active=goal_api is not None) as fence:
                if goal_api is not None and tid and bt is not None:
                    if not callable(set_goal_fn):
                        raise ValueError("Provider does not support token budget updates.")
                    set_goal_fn(tid, token_budget=int(bt), origin="user")
                updated = self.ledger.transition_goal(
                    gid, budget_tokens=bt, budget_usd=bu, budget_seconds=bs, fence=fence,
                )
            if updated["status"] == "budget_limited":
                exhausted, _ = self._check_goal_budget_exhausted(updated)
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
            self.stop_room_run(room_id, seat_handles=[handle])
            stopped_ok = self._wait_for_seat_idle(room_id, handle, timeout=1.5)
            if not stopped_ok:
                raise RuntimeError(
                    f"Goal `{gid}` pause requested, but active turn for @{handle} has not stopped yet (status remains `pause_requested`)."
                )
            with self._goal_control_fences(open_goal, target_seat, tid) as fence:
                if goal_api is not None and tid:
                    set_goal_fn = getattr(goal_api, "set_goal", None)
                    if not callable(set_goal_fn):
                        raise RuntimeError(f"Provider lacks `set_goal` capability for @{handle}; goal remains `pause_requested`.")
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
            self.stop_room_run(room_id, seat_handles=[handle])
            stopped_ok = self._wait_for_seat_idle(room_id, handle, timeout=1.5)
            if not stopped_ok:
                # I10: Never mark `cancelled` while active turn termination is unconfirmed!
                raise RuntimeError(
                    f"Goal `{gid}` clear requested, but active turn for @{handle} is still running (status remains `clear_requested`)."
                )
            with self._goal_control_fences(open_goal, target_seat, tid) as fence:
                if goal_api is not None and tid:
                    clear_goal_fn = getattr(goal_api, "clear_goal", None)
                    if not callable(clear_goal_fn):
                        # I10: Missing provider `clear_goal` capability keeps goal visibly `clear_requested`!
                        raise RuntimeError(
                            f"Provider lacks `clear_goal` capability for @{handle}; goal `{gid}` remains `clear_requested`."
                        )
                    prior = self.ledger.latest_attempt(gid)
                    if (prior and prior["status"] == "outcome_unknown"
                            and not self._prior_turn_stopped(self._probe_codex_readonly(tid, prior, goal_api=goal_api), prior)):
                        raise LeaseConflictError("Cannot clear before the previous provider turn has stopped.")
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

    def _ensure_reconcile_interaction(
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

    def _probe_codex_readonly(self, thread_id: str, attempt=None, *, goal_api: Any = None) -> Dict[str, Any]:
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
    def _prior_turn_stopped(probe, attempt):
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

    def recover_before_dispatch(self) -> None:
        """An owner must finish startup recovery before exposing mutating entry points."""
        self.ledger.cancel_interactive_interactions()
        self.ledger.cleanup_expired_dedup()
        self.reconcile_goals()

    def reconcile_goals(self, room_id: Optional[str] = None, *, auto_reap: bool = True) -> Dict[str, Any]:
        """Run 4-stage crash reconciliation for orphaned/interrupted goals (Spec v2 P0-B4, P0-B5, R4, R5).

        Never blindly replays mutating turns, falls back to `codex exec`, or switches providers.
        """
        with self._reconcile_lock:
            return self._reconcile_goals(room_id, auto_reap)

    def _reconcile_goals(self, room_id, auto_reap):
        reaped_runs = self.log.reap_orphaned_runs() if auto_reap else 0
        open_goals = self.ledger.list_open_goals(room_id=room_id, statuses=DRAIN_BLOCKING_GOAL_STATUSES)
        reconciled: List[Dict[str, Any]] = []
        run_locale = self._effective_locale()

        for goal in open_goals:
            gid = goal["goal_id"]
            rid = goal["room_id"]
            status = goal["status"]
            att = self.ledger.latest_attempt(gid)
            att_run_id = str((att or {}).get("run_id") or "")

            # Skip goals currently running in THIS live worker process.
            with self._run_lock:
                if att_run_id and att_run_id in self._inflight_runs:
                    continue

            # If a peer live PID still owns the run row, do not interfere!
            if att_run_id:
                run_row = self.log.get_run(att_run_id)
                if run_row and run_row.get("status") == "running":
                    continue

            room = self.log.get_room(rid)
            workspace = str((room or {}).get("workspace_path") or "")
            tid = str(goal.get("external_thread_id") or (att or {}).get("external_thread_id") or "")

            # 1) Interrupted control requests (`clear_requested` / `pause_requested`)
            if status == "clear_requested":
                probe = self._probe_codex_readonly(tid, att, goal_api=self._thread_goal_api(goal.get("provider"))) if self._thread_goal_api(goal.get("provider")) is not None and tid else {"probed": False}
                if (probe.get("goal_observed") and not probe.get("error") and probe.get("goal") is None
                        and (not att or self._prior_turn_stopped(probe, att))):
                    if self.ledger.record_orphan_observation(
                            goal, att, status="cancelled", report={"stage": 3, "control": "clear_confirmed",
                                                                  "reconciled_at": time.time()}):
                        reconciled.append({"goal_id": gid, "stage": 3, "status": "cancelled", "reason": "clear_confirmed"})
                else:
                    # Preserve visible `clear_requested` — never silently drop an unconfirmed clear!
                    reconciled.append({"goal_id": gid, "stage": 4, "status": "clear_requested", "reason": "clear_unconfirmed"})
                continue

            if status == "pause_requested":
                probe = self._probe_codex_readonly(tid, att, goal_api=self._thread_goal_api(goal.get("provider"))) if self._thread_goal_api(goal.get("provider")) is not None and tid else {"probed": False}
                p_goal = probe.get("goal") if isinstance(probe.get("goal"), dict) else None
                if (p_goal and str(p_goal.get("status") or "").strip().lower() == "paused"
                        and not probe.get("error") and self._same_codex_goal(goal, p_goal)
                        and (not att or self._prior_turn_stopped(probe, att))):
                    if self.ledger.record_orphan_observation(
                            goal, att, status="paused", report={"stage": 3, "control": "pause_confirmed",
                                                               "reconciled_at": time.time()}):
                        reconciled.append({"goal_id": gid, "stage": 3, "status": "paused", "reason": "pause_confirmed"})
                else:
                    reconciled.append({"goal_id": gid, "stage": 4, "status": status, "reason": "pause_unconfirmed"})
                continue

            # Only reconcile goals with interrupted/active/needs_reconcile/reserved attempts.
            if status in ("paused", "blocked", "usage_limited", "budget_limited"):
                continue

            # Stage 1: Read-only provider probe + Workspace Truth Anchor comparison
            before_anchor = (att or {}).get("workspace_anchor_before") or {}
            after_anchor = capture_workspace_anchor(str(before_anchor.get("workspace_path") or workspace), prior_anchor=before_anchor or None)
            effects = (att or {}).get("external_effects") or {}
            diff = compare_anchors(before_anchor, after_anchor, external_effects=effects)
            probe = self._probe_codex_readonly(tid, att, goal_api=self._thread_goal_api(goal.get("provider"))) if self._thread_goal_api(goal.get("provider")) is not None and tid else {"probed": False}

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
            inter = self._ensure_reconcile_interaction(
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
