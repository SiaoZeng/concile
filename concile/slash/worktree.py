"""`/worktree enable | disable | status | create | diff | apply | prune`: per-seat git worktree isolation."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from concile.i18n import t
from concile.orchestrator_common import _MENTION_RE
from concile.slash.spec import SlashCommandSpec, SlashContext, subcommand_parser


def _yes_no(flag: Any, locale: str) -> str:
    return t("value.yes" if flag else "value.no", locale)


def _enable(ctx: SlashContext) -> Dict[str, Any]:
    worktrees = ctx.deps.worktrees
    repo_info = worktrees.inspect_repo(ctx.workspace) if ctx.workspace else {}
    can_provision = bool(worktrees.is_enabled() and repo_info.get("is_git") and repo_info.get("has_commits"))
    ctx.deps.scopes.activate_isolation(ctx.room, ctx.target_handles, provision=can_provision)
    return ctx.note(t("dispatch.wt_enabled", ctx.locale), extra={"worktree_enabled": True})


def _disable(ctx: SlashContext) -> Dict[str, Any]:
    ctx.deps.log.set_room_worktree_enabled(ctx.room_id, False)
    return ctx.note(t("dispatch.wt_disabled", ctx.locale), extra={"worktree_enabled": False})


def _status(ctx: SlashContext) -> Dict[str, Any]:
    worktrees, locale = ctx.deps.worktrees, ctx.locale
    wts = worktrees.list_worktrees(ctx.room_id)
    plan = (worktrees.plan_writer_isolation(ctx.workspace, ctx.target_handles, provision=False) if ctx.workspace
            else {"mode": "no_workspace"})
    lines = [t("dispatch.wt_status", locale, mode=plan.get("mode"), count=len(wts))]
    for wt in wts:
        lines.append(t("dispatch.wt_state", locale, seat=wt["seat_handle"], path=wt["worktree_path"],
                       state=t("value.clean" if wt["clean"] else "value.dirty", locale), count=len(wt["changed_files"])))
    return ctx.note("\n".join(lines), extra={"worktrees": wts, "plan": plan})


def _create(ctx: SlashContext) -> Dict[str, Any]:
    if not ctx.workspace:
        raise ValueError(t("dispatch.wt_need_ws", ctx.locale))
    plan = ctx.deps.scopes.activate_isolation(ctx.room, ctx.target_handles, provision=True)
    return ctx.note(t("dispatch.wt_create", ctx.locale, mode=plan["mode"], seats=", ".join("@" + h for h in ctx.target_handles)),
                    extra={"plan": plan})


def _diff_line(ctx: SlashContext, seat: str, prev: Dict[str, Any]) -> str:
    return t("dispatch.wt_diff", ctx.locale, seat=seat, base=prev["base_commit"][:12], digest=prev["patch_sha256"][:12],
             apply=_yes_no(prev["can_apply"], ctx.locale), diff=prev["diff_stat"] or "—")


def _diff(ctx: SlashContext) -> Dict[str, Any]:
    worktrees = ctx.deps.worktrees
    if len(ctx.targets) == 1:
        seat = ctx.targets[0]["handle"]
        prev = worktrees.preview_patch(ctx.room_id, seat, workspace=ctx.workspace)
        return ctx.note(_diff_line(ctx, seat, prev), extra={"preview": prev})
    existing_wts = {wt["seat_handle"] for wt in worktrees.list_worktrees(ctx.room_id, lightweight=True)}
    diff_seats = [h for h in ctx.target_handles if h in existing_wts]
    if not diff_seats:
        return ctx.note(t("dispatch.wt_status", ctx.locale, mode="none", count=0), extra={"previews": {}})
    previews: Dict[str, Any] = {}
    lines: List[str] = []
    for seat in diff_seats:
        prev = worktrees.preview_patch(ctx.room_id, seat, workspace=ctx.workspace)
        previews[seat] = prev
        lines.append(_diff_line(ctx, seat, prev))
    return ctx.note("\n\n".join(lines), extra={"preview": previews[diff_seats[0]], "previews": previews})


def _apply_seat(ctx: SlashContext) -> str:
    if len(ctx.targets) == 1:
        return ctx.targets[0]["handle"]
    existing_wts = [wt["seat_handle"] for wt in ctx.deps.worktrees.list_worktrees(ctx.room_id, lightweight=True)
                    if wt["seat_handle"] in ctx.target_handles]
    if len(existing_wts) == 1:
        return existing_wts[0]
    raise ValueError(
        f"`/worktree apply` needs a seat when multiple worktrees are active "
        f"({', '.join('@' + h for h in (existing_wts or ctx.target_handles))}). Example: `/worktree apply @codex <base> <sha>`."
    )


def _apply(ctx: SlashContext) -> Dict[str, Any]:
    worktrees = ctx.deps.worktrees
    seat = _apply_seat(ctx)
    toks = _MENTION_RE.sub("", ctx.arg).strip().split()
    if len(toks) < 2:
        prev = worktrees.preview_patch(ctx.room_id, seat, workspace=ctx.workspace)
        raise ValueError(t("dispatch.wt_need_hash", ctx.locale, base=prev["base_commit"], digest=prev["patch_sha256"]))
    res = worktrees.apply_patch(ctx.room_id, seat, expected_base_commit=toks[0], expected_patch_sha256=toks[1],
                                workspace=ctx.workspace)
    return ctx.note(t("dispatch.wt_apply", ctx.locale, seat=seat, count=len(res["changed_files"]),
                      applied=_yes_no(res["applied"], ctx.locale)), extra={"apply": res})


def _prune(ctx: SlashContext) -> Dict[str, Any]:
    log, room_id = ctx.deps.log, ctx.room_id
    with log.worktree_change(room_id) as conn:
        res = ctx.deps.worktrees.prune_worktrees(room_id)
        pruned_handles = [p["seat_handle"] for p in (res.get("pruned") or []) if p.get("seat_handle")]
        if pruned_handles:
            conn.executemany(
                "DELETE FROM room_worktree_bindings WHERE room_id = ? AND seat_handle = ?",
                [(room_id, h) for h in pruned_handles],
            )
            rem = conn.execute("SELECT 1 FROM room_worktree_bindings WHERE room_id = ? LIMIT 1", (room_id,)).fetchone()
            if rem is None and not ctx.room.get("primary_writer"):
                log.set_room_worktree_enabled(room_id, False, connection=conn)
    return ctx.note(t("dispatch.wt_prune", ctx.locale, pruned=len(res["pruned"]), skipped=len(res["skipped_dirty"])),
                    extra={"prune": res})


_SUBCOMMANDS = {"enable": _enable, "disable": _disable, "status": _status, "create": _create, "diff": _diff,
                "apply": _apply, "prune": _prune}
_PARSER = subcommand_parser(tuple(_SUBCOMMANDS), "status", "status|create|diff|apply|prune")


def worktree(ctx: SlashContext) -> Optional[Dict[str, Any]]:
    handler = _SUBCOMMANDS.get(ctx.parsed.subcommand or "status")
    return handler(ctx) if handler is not None else None


WORKTREE = SlashCommandSpec(
    name="worktree", family="inspection", execution_kind="concile", insert="/worktree ",
    parser=_PARSER, handler=worktree, requires_worktrees=True, ungated_subcommands=("status", "enable", "disable"),
    default_subcommand="status",
    is_control=True,
    help={
        "en": {"usage": "/worktree enable | disable | status | create [@seat] | diff [@seat] | apply @seat | prune", "description": "Manage isolated Git worktrees per writer seat with verified patch application.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/worktree enable | disable | status | create [@seat] | diff [@seat] | apply @seat | prune", "description": "為各寫入成員管理隔離的 Git worktree 與驗證後修補套用。", "badges": ["Concile"]},
        "de": {"usage": "/worktree enable | disable | status | create [@seat] | diff [@seat] | apply @seat | prune", "description": "Verwaltet isolierte Git-Worktrees pro schreibendem Seat inkl. geprüfter Patch-Übernahme.", "badges": ["Concile"]},
    },
)

SPECS: Tuple[SlashCommandSpec, ...] = (WORKTREE,)
