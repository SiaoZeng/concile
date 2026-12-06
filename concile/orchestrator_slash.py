"""Concile-managed slash command dispatch, worktree isolation activation, and workflow resume."""

from __future__ import annotations

import hashlib
import shlex
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from concile.event_log import VALID_ACCESS_MODES
from concile.git_utils import DIFF_SAFETY_OPTIONS, run_git
from concile.i18n import t
from concile.orchestrator_common import _MENTION_RE
from concile.redaction import normalize_seat_handle, redact_text
from concile.slash_commands import discover_workspace_skills
from concile.workflows import WorkflowError
from concile.workspace_evidence import rewind_patch
from concile.worktree_manager import WorktreeError
from concile.log import get_logger

logger = get_logger(__name__)

class OrchestratorSlashMixin:
    """Concile-managed slash command dispatch, worktree isolation activation, and workflow resume."""

    def activate_isolation(self, room: Dict[str, Any], seats: Sequence[str], *,
                           provision: bool, primary_writer: Optional[str] = None) -> Dict[str, Any]:
        rid = room["room_id"]
        if not room.get("workspace_path"):
            raise ValueError(t("worktree.reconfigure", self._effective_locale()))
        with self.log.worktree_change(rid) as conn:
            plan = self.worktrees.plan_writer_isolation(room["workspace_path"], seats, room_id=rid,
                                                        provision=provision, primary_writer=primary_writer)
            if plan["mode"] == "non_git_single_writer" and not primary_writer and len(seats) != 1:
                raise ValueError(t("worktree.choose_writer", self._effective_locale()))
            self.log.set_room_worktree_enabled(
                rid, True, primary_writer=plan["primary_writer"] or "", connection=conn,
                bindings={h: info["worktree_path"] for h, info in plan["worktrees"].items()},
            )
            return plan

    def _seat_execution_scope(self, room: Dict[str, Any], seat: Dict[str, Any]):
        workspace = str(room.get("workspace_path") or "")
        mode = "read-only" if seat.get("plan_mode") else (seat.get("access_mode") or room.get("default_access_mode") or "read-only")
        if not room.get("worktree_enabled"):
            return workspace, mode
        primary = room.get("primary_writer")
        if primary:
            if not Path(workspace).is_dir() or self.worktrees.has_commits(workspace):
                raise ValueError(t("worktree.reconfigure", self._effective_locale()))
            return workspace, mode if seat["handle"] == primary else "read-only"
        binding = self.log.worktree_binding(room["room_id"], seat["handle"])
        cwd = self.worktrees.dispatch_workspace(room["room_id"], seat["handle"], workspace, binding)
        return cwd, "read-only" if mode == "read-only" else "workspace-edit"

    def _room_seat_policy(self, room: Dict[str, Any], seat: Dict[str, Any], locale: str) -> Dict[str, Any]:
        configured = seat.get("access_mode") or room.get("default_access_mode") or "read-only"
        try:
            _, mode = self._seat_execution_scope(room, seat)
        except (ValueError, WorktreeError, OSError):
            return {"configured_access_mode": configured, "effective_access_mode": "unavailable",
                    "enforceable": False, "blocked": True, "enforcement": "none",
                    "blocks_file_writes": False, "blocks_shell": False, "blocks_mcp_mutations": False,
                    "reason": t("worktree.reconfigure", locale)}
        policy = self.resolve_seat_access_policy(seat["provider"], mode, locale=locale)
        policy["configured_access_mode"] = configured
        return policy

    def _handle_concile_slash(
        self,
        *,
        room: Dict[str, Any],
        targets: List[Dict[str, Any]],
        parsed_slash: Any,
        run_locale: str,
        explicit_targets: Optional[Sequence[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Execute Concile-native control, inspection, and discovery slash commands without invoking an LLM turn."""
        name = parsed_slash.name
        action = parsed_slash.action
        arg = str(parsed_slash.arg or "").strip()
        room_id = room["room_id"]
        workspace = str(room.get("workspace_path") or "")
        target_handles = [c["handle"] for c in targets]

        def _note_reply(content: str, *, meta: Optional[Dict[str, Any]] = None, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
            ev = self.log.append_event(
                room_id,
                author_seat="user",
                kind="system_note",
                content=content,
                target_seats=target_handles,
                metadata={"slash": name, **(meta or {})},
            )
            return {
                "run_id": "",
                "round_id": "",
                "room_id": room_id,
                "targets": target_handles,
                "question_event_id": ev["event_id"],
                "run": None,
                **(extra or {}),
            }

        if name == "steer":
            clean_steer = _MENTION_RE.sub("", arg).strip()
            if not clean_steer:
                raise ValueError(t("dispatch.syntax", run_locale, command='/steer <guidance>'))
            res = self.steer_seat(room_id, clean_steer, seat_handle=targets[0]["handle"])
            return {
                "run_id": str(res.get("run_id") or ""),
                "round_id": "",
                "room_id": room_id,
                "targets": [str(res.get("seat_handle") or targets[0]["handle"])],
                "question_event_id": str(res.get("event_id") or ""),
                "steer": res,
                "run": None,
            }

        if name == "fork":
            selected_sessions = [(cfg, self.log.get_seat_session(room_id, cfg["handle"]) or {}) for cfg in targets]
            for cfg, session in selected_sessions:
                if (cfg["provider"] == "codex" and session.get("external_thread_id")
                        and not callable(getattr(self.codex, "fork_thread", None))):
                    raise ValueError(t("slash.fork_unavailable", run_locale, seat=cfg["handle"]))
            clean_fork_title = _MENTION_RE.sub("", arg).strip() or None
            forked = self.log.fork_room(room_id, title=clean_fork_title)
            forked_threads, fork_status = {}, {}
            for cfg, session in selected_sessions:
                handle, provider = cfg["handle"], cfg["provider"]
                parent_tid = session.get("external_thread_id") or ""
                fork_status[handle] = "history_only"
                if not parent_tid:
                    continue
                if provider == "claude":
                    self.log.upsert_seat_session(forked["room_id"], handle, transport="claude_fork_pending")
                    self.log.update_seat_session_meta(forked["room_id"], handle, parent_thread_id=parent_tid)
                    fork_status[handle] = "pending_first_turn"
                elif provider == "codex":
                    try:
                        result = self.codex.fork_thread(parent_tid)
                        thread = result.get("thread") or result
                        new_tid = str(thread.get("id") or result.get("thread_id") or "").strip()
                        if not new_tid or new_tid == parent_tid:
                            raise ValueError("Provider did not return a new thread ID.")
                        self.log.upsert_seat_session(forked["room_id"], handle, external_thread_id=new_tid,
                                                     transport=session.get("transport") or provider)
                        self.log.update_seat_session_meta(forked["room_id"], handle, parent_thread_id=parent_tid)
                        forked_threads[handle] = new_tid
                        fork_status[handle] = "forked"
                    except Exception as exc:
                        logger.debug("Codex thread fork failed", exc_info=True)
                        fork_status[handle] = "failed"
                        self.log.append_event(forked["room_id"], author_seat="user", kind="system_note",
                                              content=t("slash.fork_failed", run_locale, seat=handle,
                                                        detail=redact_text(str(exc))[:300]))
            ev = self.log.append_event(
                forked["room_id"],
                author_seat="user",
                kind="system_note",
                content=t("slash.fork_created", run_locale, parent=room_id, seq=forked.get("parent_event_seq", 0), child=forked["room_id"]) + "\n" + "\n".join(f"@{h}: {t('slash.fork_status_' + status, run_locale)}" for h, status in fork_status.items()),
                metadata={"fork": True, "parent_room_id": room_id, "forked_threads": forked_threads, "fork_status": fork_status},
            )
            return {
                "run_id": "",
                "round_id": "",
                "room_id": forked["room_id"],
                "targets": target_handles,
                "forked_room": forked,
                "forked_threads": forked_threads,
                "fork_status": fork_status,
                "question_event_id": ev["event_id"],
                "run": None,
            }

        if name == "rewind":
            req_seq = parsed_slash.params.get("target_seq")
            scope = str(parsed_slash.params.get("rewind_scope") or "chat_only")
            events = self.log.list_events(room_id, limit=500)
            if isinstance(req_seq, int):
                target_seq = max(0, req_seq)
            else:
                q_seqs = [int(e["seq"]) for e in events if e.get("kind") == "question"]
                anchor_seq = q_seqs[-1] if q_seqs else (int(events[-1]["seq"]) if events else 0)
                prev_room_seqs = [int(e["seq"]) for e in events if int(e["seq"]) < anchor_seq]
                target_seq = prev_room_seqs[-1] if prev_room_seqs else 0
            preview = self.log.rewind_preview(room_id, target_seq, workspace)
            to_remove = preview["count"]
            patch = rewind_patch(workspace, preview["base_head"])
            git_verified = patch is not None
            patch_hash = hashlib.sha256(patch[2]).hexdigest() if patch else ""
            options = ["confirm_chat_only", "confirm_chat_and_files", "cancel"] if git_verified else ["confirm_chat_only", "cancel"]
            inter = self.ledger.create_interaction(
                room_id=room_id,
                seat_handle="user",
                kind="rewind_confirm",
                payload={
                    "target_seq": target_seq,
                    "events_to_remove": to_remove,
                    "rewind_scope": scope,
                    "git_verified": git_verified,
                    "base_head": preview["base_head"],
                    "changed_files": patch[1] if patch else [],
                    "options": options,
                },
                scope={
                    "target_seq": target_seq,
                    "workspace_anchor_hash": patch_hash,
                    "latest_seq": max(target_seq, preview["latest"]),
                    "allowed_decisions": options,
                },
                ttl_seconds=1800.0,
            )
            note = (
                t("dispatch.rewind_preview", run_locale, seq=target_seq, count=to_remove, files=t("value.yes" if git_verified else "value.no", run_locale), interaction=inter["interaction_id"])
            )
            return _note_reply(note, meta={"rewind_preview": True, "interaction_id": inter["interaction_id"]}, extra={"interaction": inter})

        if name == "clear":
            if parsed_slash.leading_mentions or explicit_targets or _MENTION_RE.search(str(parsed_slash.raw_prompt or "")):
                for h in target_handles:
                    self.log.clear_seat_session(room_id, h)
                cleared_desc = ", ".join(f"@{h}" for h in target_handles)
            else:
                self.log.clear_seat_sessions(room_id)
                cleared_desc = t("dispatch.all", run_locale)
            return _note_reply(t("dispatch.clear", run_locale, seats=cleared_desc), meta={"cleared": cleared_desc})

        if name == "plan" and action in ("plan_on", "plan_off"):
            enabled = action == "plan_on"
            self.log.set_plan_mode(room_id, target_handles, enabled)
            return _note_reply(t("slash.plan_changed", run_locale, action=action,
                                 seats=", ".join("@" + h for h in target_handles)),
                               meta={"plan_mode": enabled})

        if name == "schedule":
            sub = parsed_slash.subcommand or "list"
            if sub == "list":
                rows = self.scheduler.list_schedules(room_id=room_id)
                if not rows:
                    summary = t("dispatch.schedule_empty", run_locale)
                else:
                    lines = [f"- `{r['schedule_id']}` ({r['status']}) @{r['seat_handle']} [{r['kind']} `{r['expr']}`]: {r['prompt'][:80]}" for r in rows[:20]]
                    summary = t("dispatch.schedules", run_locale) + "\n".join(lines)
                return _note_reply(summary, meta={"schedule_action": "list"}, extra={"schedules": rows})
            if sub == "once":
                parts = arg.split(None, 1)
                if len(parts) < 2 or not parts[1].strip():
                    raise ValueError(t("dispatch.syntax", run_locale, command='/schedule once <delay_or_iso> <prompt>'))
                created_recs = [
                    self.scheduler.create_schedule(
                        room_id=room_id,
                        seat_handle=cfg["handle"],
                        kind="once",
                        expr=parts[0],
                        prompt=parts[1].strip(),
                    )
                    for cfg in targets
                ]
                if len(created_recs) == 1:
                    rec = created_recs[0]
                    return _note_reply(
                        t("dispatch.schedule_created", run_locale, sid=rec["schedule_id"], expr=rec["expr"], seat=rec["seat_handle"], prompt=rec["prompt"][:100]),
                        meta={"schedule_id": rec["schedule_id"], "schedule_action": "once"},
                        extra={"schedule": rec},
                    )
                lines = [
                    t("dispatch.schedule_created", run_locale, sid=r["schedule_id"], expr=r["expr"], seat=r["seat_handle"], prompt=r["prompt"][:100])
                    for r in created_recs
                ]
                return _note_reply(
                    "\n".join(lines),
                    meta={"schedule_ids": [r["schedule_id"] for r in created_recs], "schedule_action": "once"},
                    extra={"schedule": created_recs[0], "schedules": created_recs},
                )
            if sub == "cron":
                try:
                    toks = shlex.split(arg)
                except ValueError:
                    toks = arg.split()
                if len(toks) >= 2 and len(toks[0].split()) == 5:
                    cron_expr = toks[0]
                    body = " ".join(toks[1:]).strip()
                elif len(toks) >= 6:
                    cron_expr = " ".join(toks[:5])
                    body = " ".join(toks[5:]).strip()
                else:
                    raise ValueError(t("dispatch.syntax", run_locale, command='/schedule cron "<cron, local time>" <prompt>'))
                created_recs = [
                    self.scheduler.create_schedule(
                        room_id=room_id,
                        seat_handle=cfg["handle"],
                        kind="cron",
                        expr=cron_expr,
                        prompt=body,
                    )
                    for cfg in targets
                ]
                if len(created_recs) == 1:
                    rec = created_recs[0]
                    return _note_reply(
                        t("dispatch.schedule_created", run_locale, sid=rec["schedule_id"], expr=rec["expr"], seat=rec["seat_handle"], prompt=rec["prompt"][:100]),
                        meta={"schedule_id": rec["schedule_id"], "schedule_action": "cron"},
                        extra={"schedule": rec},
                    )
                lines = [
                    t("dispatch.schedule_created", run_locale, sid=r["schedule_id"], expr=r["expr"], seat=r["seat_handle"], prompt=r["prompt"][:100])
                    for r in created_recs
                ]
                return _note_reply(
                    "\n".join(lines),
                    meta={"schedule_ids": [r["schedule_id"] for r in created_recs], "schedule_action": "cron"},
                    extra={"schedule": created_recs[0], "schedules": created_recs},
                )
            if sub == "pause":
                if not arg:
                    raise ValueError(t("dispatch.syntax", run_locale, command='/schedule pause <schedule_id>'))
                rec = self.scheduler.pause_schedule(arg.split()[0], room_id=room_id)
                if rec is None:
                    raise ValueError(t("dispatch.unknown_schedule", run_locale, sid=arg))
                return _note_reply(t("dispatch.schedule_pause", run_locale, sid=rec["schedule_id"]), extra={"schedule": rec})
            if sub == "resume":
                if not arg:
                    raise ValueError(t("dispatch.syntax", run_locale, command='/schedule resume <schedule_id>'))
                rec = self.scheduler.resume_schedule(arg.split()[0], room_id=room_id)
                if rec is None:
                    raise ValueError(t("dispatch.unknown_schedule", run_locale, sid=arg))
                return _note_reply(t("dispatch.schedule_resume", run_locale, sid=rec["schedule_id"]), extra={"schedule": rec})
            if sub == "delete":
                if not arg:
                    raise ValueError(t("dispatch.syntax", run_locale, command='/schedule delete <schedule_id>'))
                sid = arg.split()[0]
                ok = self.scheduler.delete_schedule(sid, room_id=room_id)
                if not ok:
                    raise ValueError(t("dispatch.unknown_schedule", run_locale, sid=sid))
                return _note_reply(t("dispatch.schedule_deleted", run_locale, sid=sid), extra={"deleted": True, "schedule_id": sid})

        if name == "diff":
            parts_out: List[str] = []
            diff_data: Dict[str, Any] = {"workspace": workspace, "git_status": "", "diff_stat": "", "worktrees": []}
            if workspace and Path(workspace).is_dir():
                repo = self.worktrees.inspect_repo(workspace)
                if repo.get("is_git") and repo.get("git_root"):
                    gr = str(repo["git_root"])
                    rc_st, out_st, _ = run_git(Path(gr), ["status", "--porcelain=v1"], timeout=15)
                    rc_df, out_df, _ = run_git(Path(gr), ["diff", *DIFF_SAFETY_OPTIONS, "--stat"], timeout=15)
                    diff_data["git_status"] = redact_text(out_st.decode("utf-8", errors="replace").strip()) if rc_st == 0 else ""
                    diff_data["diff_stat"] = redact_text(out_df.decode("utf-8", errors="replace").strip()) if rc_df == 0 else ""
                    parts_out.append(t("dispatch.diff_header", run_locale, workspace=gr, status=diff_data["git_status"] or t("value.clean", run_locale)))
                    if diff_data["diff_stat"]:
                        parts_out.append(diff_data["diff_stat"])
                else:
                    parts_out.append(t("dispatch.diff_nongit", run_locale, workspace=workspace))
            else:
                parts_out.append(t("dispatch.diff_empty", run_locale))
            wts = self.worktrees.list_worktrees(room_id)
            diff_data["worktrees"] = wts
            for wt in wts:
                parts_out.append(
                    t("dispatch.diff_wt", run_locale, seat=wt["seat_handle"], state=t("value.clean" if wt["clean"] else "value.dirty", run_locale), count=len(wt.get("changed_files") or []))
                )
            return _note_reply("\n".join(parts_out), meta={"diff": diff_data}, extra={"diff": diff_data})

        if name == "context":
            events = self.log.list_events(room_id, limit=500)
            sessions = list(self.log.list_seat_sessions(room_id).values())
            goals = self.ledger.list_goals(room_id, open_only=True)
            atts = self.attachments.list_attachments(room_id)
            extra_dirs = list(room.get("extra_dirs") or [])
            ctx = {
                "events_count": len(events),
                "latest_seq": int(events[-1]["seq"]) if events else 0,
                "workspace": workspace,
                "extra_dirs": extra_dirs,
                "sessions": [
                    {
                        "seat": s["seat_handle"],
                        "thread_id": s.get("external_thread_id", ""),
                        "last_projected_seq": s.get("last_projected_seq", 0),
                        "worktree_path": s.get("worktree_path", ""),
                    }
                    for s in sessions
                ],
                "open_goals": len(goals),
                "attachments": len(atts),
            }
            lines = [
                t("dispatch.context", run_locale, **ctx),
                t("dispatch.workspace", run_locale, workspace=workspace or "—") + (t("dispatch.extra_dirs", run_locale, paths=", ".join(extra_dirs)) if extra_dirs else ""),
            ]
            for s in ctx["sessions"]:
                lines.append(f"- @{s['seat']}: seq={s['last_projected_seq']} thread=`{s['thread_id'] or 'new'}`")
            return _note_reply("\n".join(lines), meta={"context": ctx}, extra={"context": ctx})

        if name == "usage":
            sessions = list(self.log.list_seat_sessions(room_id).values())
            goals = self.ledger.list_goals(room_id, open_only=False, limit=20)
            usage_summary: Dict[str, Any] = {
                "seats": {s["seat_handle"]: s.get("last_usage") or {} for s in sessions},
                "goals": [
                    {
                        "goal_id": g["goal_id"],
                        "seat": g["seat_handle"],
                        "status": g["status"],
                        "used_tokens": g["used_tokens"],
                        "used_usd": g["used_usd"],
                        "used_seconds": g["used_seconds"],
                    }
                    for g in goals
                ],
            }
            lines = [t("dispatch.usage", run_locale)]
            for s in sessions:
                lu = s.get("last_usage") or {}
                if lu:
                    cost = f"${lu['cost_usd']:.4f}" if isinstance(lu.get("cost_usd"), (int, float)) else "—"
                    lines.append(t("dispatch.seat_usage", run_locale, seat=s["seat_handle"], tokens=lu.get("total_tokens", "—"), cost=cost))
            for g in usage_summary["goals"][:5]:
                lines.append(
                    f"- Goal `{g['goal_id']}` (@{g['seat']}, {g['status']}): "
                    f"{g['used_tokens']} tokens · ${float(g['used_usd']):.4f} · {g['used_seconds']}s"
                )
            if len(lines) == 1:
                lines.append(t("dispatch.usage_empty", run_locale))
            return _note_reply("\n".join(lines), meta={"usage": usage_summary}, extra={"usage": usage_summary})

        if name == "tasks":
            runs = self.log.list_active_runs(room_id=room_id, limit=None)
            goals = self.ledger.list_open_goals(room_id=room_id)
            wfs = self.workflows.list_workflows(room_id, open_only=True, limit=None)
            scheds = self.scheduler.list_schedules(room_id=room_id, status="active", limit=None)
            tasks_data = {"active_runs": runs, "open_goals": goals, "active_workflows": wfs, "active_schedules": scheds}
            lines = [
                t("dispatch.tasks", run_locale, runs=len(runs), goals=len(goals), workflows=len(wfs), schedules=len(scheds))
            ]
            for g in goals:
                lines.append(f"- Goal `{g['goal_id']}` (@{g['seat_handle']}): {g['status']} — {g['objective'][:80]}")
            for w in wfs:
                lines.append(f"- Workflow `{w['workflow_id']}` ({w['kind']}): {w['status']} step {w['current_step_index']}/{len(w['steps'])}")
            for sc in scheds:
                lines.append(f"- Schedule `{sc['schedule_id']}` (@{sc['seat_handle']}): {sc['kind']} `{sc['expr']}`")
            return _note_reply("\n".join(lines), meta={"tasks": True}, extra={"tasks": tasks_data})

        if name == "add-dir":
            clean_dir = _MENTION_RE.sub("", arg).strip()
            if not clean_dir:
                raise ValueError(t("dispatch.syntax", run_locale, command='/add-dir <path>'))
            updated_room = self.log.add_room_dir(room_id, clean_dir)
            return _note_reply(
                t("dispatch.add_dir", run_locale, path=clean_dir, count=len(updated_room.get("extra_dirs") or [])),
                meta={"extra_dirs": updated_room.get("extra_dirs") or []},
                extra={"extra_dirs": updated_room.get("extra_dirs") or []},
            )

        if name == "worktree":
            sub = parsed_slash.subcommand or "status"
            if sub == "enable":
                repo_info = self.worktrees.inspect_repo(workspace) if workspace else {}
                can_provision = bool(self.worktrees.is_enabled() and repo_info.get("is_git") and repo_info.get("has_commits"))
                self.activate_isolation(room, target_handles, provision=can_provision)
                return _note_reply(t("dispatch.wt_enabled", run_locale), extra={"worktree_enabled": True})
            if sub == "disable":
                self.log.set_room_worktree_enabled(room_id, False)
                return _note_reply(t("dispatch.wt_disabled", run_locale), extra={"worktree_enabled": False})
            if sub == "status":
                wts = self.worktrees.list_worktrees(room_id)
                plan = self.worktrees.plan_writer_isolation(workspace, target_handles, provision=False) if workspace else {"mode": "no_workspace"}
                lines = [t("dispatch.wt_status", run_locale, mode=plan.get("mode"), count=len(wts))]
                for wt in wts:
                    lines.append(t("dispatch.wt_state", run_locale, seat=wt["seat_handle"], path=wt["worktree_path"], state=t("value.clean" if wt["clean"] else "value.dirty", run_locale), count=len(wt["changed_files"])))
                return _note_reply("\n".join(lines), extra={"worktrees": wts, "plan": plan})
            if sub == "create":
                if not workspace:
                    raise ValueError(t("dispatch.wt_need_ws", run_locale))
                plan = self.activate_isolation(room, target_handles, provision=True)
                return _note_reply(
                    t("dispatch.wt_create", run_locale, mode=plan["mode"], seats=", ".join("@"+h for h in target_handles)),
                    extra={"plan": plan},
                )
            if sub == "diff":
                if len(targets) == 1:
                    seat = targets[0]["handle"]
                    prev = self.worktrees.preview_patch(room_id, seat, workspace=workspace)
                    return _note_reply(
                        t("dispatch.wt_diff", run_locale, seat=seat, base=prev["base_commit"][:12], digest=prev["patch_sha256"][:12], apply=t("value.yes" if prev["can_apply"] else "value.no", run_locale), diff=prev["diff_stat"] or "—"),
                        extra={"preview": prev},
                    )
                existing_wts = {wt["seat_handle"] for wt in self.worktrees.list_worktrees(room_id, lightweight=True)}
                diff_seats = [h for h in target_handles if h in existing_wts]
                if not diff_seats:
                    return _note_reply(t("dispatch.wt_status", run_locale, mode="none", count=0), extra={"previews": {}})
                previews: Dict[str, Any] = {}
                lines = []
                for seat in diff_seats:
                    prev = self.worktrees.preview_patch(room_id, seat, workspace=workspace)
                    previews[seat] = prev
                    lines.append(
                        t("dispatch.wt_diff", run_locale, seat=seat, base=prev["base_commit"][:12], digest=prev["patch_sha256"][:12], apply=t("value.yes" if prev["can_apply"] else "value.no", run_locale), diff=prev["diff_stat"] or "—")
                    )
                first_prev = previews[diff_seats[0]]
                return _note_reply("\n\n".join(lines), extra={"preview": first_prev, "previews": previews})
            if sub == "apply":
                if len(targets) == 1:
                    seat = targets[0]["handle"]
                else:
                    existing_wts = [wt["seat_handle"] for wt in self.worktrees.list_worktrees(room_id, lightweight=True) if wt["seat_handle"] in target_handles]
                    if len(existing_wts) == 1:
                        seat = existing_wts[0]
                    else:
                        raise ValueError(
                            f"`/worktree apply` needs a seat when multiple worktrees are active "
                            f"({', '.join('@' + h for h in (existing_wts or target_handles))}). Example: `/worktree apply @codex <base> <sha>`."
                        )
                clean_arg = _MENTION_RE.sub("", arg).strip()
                toks = clean_arg.split()
                if len(toks) < 2:
                    prev = self.worktrees.preview_patch(room_id, seat, workspace=workspace)
                    raise ValueError(
                        t("dispatch.wt_need_hash", run_locale, base=prev["base_commit"], digest=prev["patch_sha256"])
                    )
                res = self.worktrees.apply_patch(room_id, seat, expected_base_commit=toks[0], expected_patch_sha256=toks[1], workspace=workspace)
                return _note_reply(
                    t("dispatch.wt_apply", run_locale, seat=seat, count=len(res["changed_files"]), applied=t("value.yes" if res["applied"] else "value.no", run_locale)),
                    extra={"apply": res},
                )
            if sub == "prune":
                with self.log.worktree_change(room_id) as conn:
                    res = self.worktrees.prune_worktrees(room_id)
                    pruned_handles = [p["seat_handle"] for p in (res.get("pruned") or []) if p.get("seat_handle")]
                    if pruned_handles:
                        conn.executemany(
                            "DELETE FROM room_worktree_bindings WHERE room_id = ? AND seat_handle = ?",
                            [(room_id, h) for h in pruned_handles],
                        )
                        rem = conn.execute(
                            "SELECT 1 FROM room_worktree_bindings WHERE room_id = ? LIMIT 1", (room_id,)
                        ).fetchone()
                        if rem is None and not room.get("primary_writer"):
                            self.log.set_room_worktree_enabled(room_id, False, connection=conn)
                return _note_reply(
                    t("dispatch.wt_prune", run_locale, pruned=len(res["pruned"]), skipped=len(res["skipped_dirty"])),
                    extra={"prune": res},
                )

        if name in ("model", "effort", "mode"):
            clean_arg = _MENTION_RE.sub("", arg).strip()
            if not clean_arg:
                if name == "model":
                    cur = ", ".join(f"@{c['handle']}={c.get('model') or 'default'}" for c in targets)
                    return _note_reply(cur, meta={"model": cur}, extra={"model": cur})
                raise ValueError(t("dispatch.syntax", run_locale, command=f"/{name} <value>"))
            val = clean_arg.split()[0].strip()
            if name == "mode":
                val = val.lower()
                if val not in VALID_ACCESS_MODES:
                    raise ValueError(t("dispatch.invalid_mode", run_locale, mode=val, valid=", ".join(sorted(VALID_ACCESS_MODES))))
            elif name == "effort":
                val = val.lower()
                if val not in ("off", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"):
                    raise ValueError(t("dispatch.syntax", run_locale, command="/effort <off|low|medium|high|xhigh|max|ultra>"))
            tset = set(target_handles)
            updated_cfgs = []
            field_key = "access_mode" if name == "mode" else name
            for cfg in room.get("seat_configs") or []:
                copy = dict(cfg)
                if copy["handle"] in tset:
                    copy[field_key] = val
                updated_cfgs.append(copy)
            self.log.ensure_room(room_id=room_id, seat_configs=updated_cfgs)
            extra_notes = []
            if name == "mode":
                for c in targets:
                    pol = self.resolve_seat_access_policy(c.get("provider", ""), val, locale=run_locale)
                    if pol.get("blocked"):
                        extra_notes.append(t("dispatch.seat_unavailable", run_locale, seat=c["handle"], reason=pol.get("reason")))
            suffix = (" — " + "; ".join(extra_notes)) if extra_notes else ""
            return _note_reply(
                t("dispatch.set_value", run_locale, setting=name, seats=", ".join("@"+h for h in target_handles), value=val, suffix=suffix),
                meta={field_key: val},
                extra={field_key: val},
            )

        if name == "skills":
            ws_skills = discover_workspace_skills(workspace)
            lines = [t("dispatch.skills", run_locale, count=len(ws_skills))] + [
                f"- `/{sk['name']}` ({sk['origin']}): {sk['description']}" for sk in ws_skills[:30]
            ]
            return _note_reply("\n".join(lines), extra={"skills": ws_skills})

        if name == "agents":
            agy_agents = self._safe_call(getattr(self.agy, "list_agents", None), [])
            seats_desc = [f"- @{c['handle']} ({c.get('provider')}, model={c.get('model')}, enabled={c.get('enabled')})" for c in room.get("seat_configs") or []]
            ag_desc = [f"- agy agent `{a['name']}`: {a.get('description', '')}" for a in (agy_agents or [])[:20]]
            lines = [t("dispatch.agents", run_locale)] + seats_desc + ([t("dispatch.agy_agents", run_locale)] + ag_desc if ag_desc else [])
            return _note_reply("\n".join(lines), extra={"seats": room.get("seat_configs") or [], "agy_agents": agy_agents})

        if name == "mcp":
            lines = [t("dispatch.mcp", run_locale)]
            mcp_map: Dict[str, Any] = {}
            for cfg in room.get("seat_configs") or []:
                pol = self.resolve_seat_access_policy(
                    cfg.get("provider", ""),
                    cfg.get("access_mode") or room.get("default_access_mode") or "read-only",
                    locale=run_locale,
                )
                mcp_map[cfg["handle"]] = {
                    "provider": cfg.get("provider"),
                    "effective_access_mode": pol["effective_access_mode"],
                    "blocks_mcp_mutations": pol["blocks_mcp_mutations"],
                    "enforcement": pol["enforcement"],
                }
                lines.append(
                    f"- @{cfg['handle']} ({cfg.get('provider')}): mode=`{pol['effective_access_mode']}` "
                    f"blocks_mcp_mutations={pol['blocks_mcp_mutations']} ({pol['enforcement']})"
                )
            return _note_reply("\n".join(lines), extra={"mcp": mcp_map})

        if name == "hooks":
            hooks_found: List[str] = []
            if workspace:
                ws = Path(workspace)
                for rel in (".claude/settings.json", ".agents/hooks", ".git/hooks"):
                    cand = ws / rel
                    if cand.exists():
                        hooks_found.append(str(cand))
            lines = [
                t("dispatch.hooks", run_locale, bridge=t("value.yes" if self._interactive_approvals_enabled else "value.no", run_locale), worktrees=t("value.yes" if self.worktrees.is_enabled() else "value.no", run_locale), paths=", ".join(hooks_found) or "—")
            ]
            return _note_reply("\n".join(lines), extra={"hooks": hooks_found})

        return None

    def resume_workflow(self, room_id, workflow_id, *, verifier_seat="", wait_seconds=0, verify_only=False, reserved_request=None):
        wf = self.workflows.get_workflow(workflow_id)
        if not wf or wf["room_id"] != room_id:
            raise ValueError("Unknown workflow in room.")
        verifier = normalize_seat_handle(verifier_seat) if str(verifier_seat or "").strip() else wf["verifier_seat"]
        builders = {step["seat"] or wf["builder_seat"] for step in wf["steps"]}
        if verifier and verifier in builders:
            raise WorkflowError("Verification requires an independent seat.")
        if verify_only and not verifier:
            raise WorkflowError("Verification requires an independent seat.")
        remaining = {step["seat"] or wf["builder_seat"] for step in wf["steps"] if step["status"] != "completed"}
        if not verify_only and wf["status"] == "rejected":
            failed_indices = (wf.get("verifier_result") or {}).get("evidence_audit", {}).get("failed_step_indices") or []
            if failed_indices:
                for idx in failed_indices:
                    if isinstance(idx, int) and 0 <= idx < len(wf["steps"]):
                        remaining.add(wf["steps"][idx].get("seat") or wf["builder_seat"])
            else:
                remaining.add(wf["builder_seat"])
        handles = remaining | ({verifier} if verifier else set())
        room = self.log.get_room(room_id)
        if not handles or not handles.issubset({cfg["handle"] for cfg in room["seat_configs"] if cfg["enabled"]}):
            raise WorkflowError("Workflow requires enabled seats for its remaining roles.")
        return self.send_message(room_id=room_id, prompt="", explicit_targets=sorted(handles),
                                 workflow_id=workflow_id, workflow_verifier=verifier, workflow_verify_only=verify_only,
                                 wait_seconds=wait_seconds, reserved_request=reserved_request)
