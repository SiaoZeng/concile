"""`/schedule list | once | cron | pause | resume | delete`: the room's persistent timers, answered by Concile.

A command that changes a schedule is parsed into the dispatch API's typed `ScheduleActionRequest`
(`dispatch_models.parse_request("schedule_action", ...)`), the same request the app's `schedule_action` uses.
"""

from __future__ import annotations

import shlex
from typing import Any, Dict, Optional, Tuple

from concile.dispatch_models import ScheduleActionRequest, parse_request
from concile.i18n import t
from concile.log import get_logger
from concile.slash.spec import SlashCommandSpec, SlashContext, subcommand_parser

logger = get_logger(__name__)

_CRON_SYNTAX = '/schedule cron "<cron, local time>" <prompt>'


def _request(ctx: SlashContext, subaction: str, **payload: Any) -> ScheduleActionRequest:
    request = parse_request("schedule_action", {"room_id": ctx.room_id, "subaction": subaction, "payload": payload},
                            strict=True)
    assert isinstance(request, ScheduleActionRequest)
    return request


def _created(ctx: SlashContext, sub: str, request: ScheduleActionRequest) -> Dict[str, Any]:
    """Create the request's schedule for every target seat and answer with one line per schedule."""
    pl = request.payload
    recs = [ctx.deps.scheduler.create_schedule(room_id=ctx.room_id, seat_handle=cfg["handle"], kind=pl.kind,
                                               expr=pl.expr, prompt=pl.prompt)
            for cfg in ctx.targets]
    lines = [t("dispatch.schedule_created", ctx.locale, sid=r["schedule_id"], expr=r["expr"], seat=r["seat_handle"],
               prompt=r["prompt"][:100]) for r in recs]
    if len(recs) == 1:
        return ctx.note(lines[0], meta={"schedule_id": recs[0]["schedule_id"], "schedule_action": sub},
                        extra={"schedule": recs[0]})
    return ctx.note("\n".join(lines), meta={"schedule_ids": [r["schedule_id"] for r in recs], "schedule_action": sub},
                    extra={"schedule": recs[0], "schedules": recs})


def _list(ctx: SlashContext) -> Dict[str, Any]:
    rows = ctx.deps.scheduler.list_schedules(room_id=ctx.room_id)
    if not rows:
        summary = t("dispatch.schedule_empty", ctx.locale)
    else:
        lines = [f"- `{r['schedule_id']}` ({r['status']}) @{r['seat_handle']} [{r['kind']} `{r['expr']}`]: {r['prompt'][:80]}" for r in rows[:20]]
        summary = t("dispatch.schedules", ctx.locale) + "\n".join(lines)
    return ctx.note(summary, meta={"schedule_action": "list"}, extra={"schedules": rows})


def _once(ctx: SlashContext) -> Dict[str, Any]:
    parts = ctx.arg.split(None, 1)
    if len(parts) < 2 or not parts[1].strip():
        raise ValueError(t("dispatch.syntax", ctx.locale, command='/schedule once <delay_or_iso> <prompt>'))
    return _created(ctx, "once", _request(ctx, "create", kind="once", expr=parts[0], prompt=parts[1].strip()))


def _cron(ctx: SlashContext) -> Dict[str, Any]:
    arg = ctx.arg
    try:
        toks = shlex.split(arg)
    except ValueError:
        logger.debug("unbalanced quotes in a /schedule cron argument; splitting on whitespace", exc_info=True)
        toks = arg.split()
    if len(toks) >= 2 and len(toks[0].split()) == 5:
        cron_expr, body = toks[0], " ".join(toks[1:]).strip()
    elif len(toks) >= 6:
        cron_expr, body = " ".join(toks[:5]), " ".join(toks[5:]).strip()
    else:
        raise ValueError(t("dispatch.syntax", ctx.locale, command=_CRON_SYNTAX))
    return _created(ctx, "cron", _request(ctx, "create", kind="cron", expr=cron_expr, prompt=body))


def _schedule_id(ctx: SlashContext, sub: str) -> ScheduleActionRequest:
    if not ctx.arg:
        raise ValueError(t("dispatch.syntax", ctx.locale, command=f"/schedule {sub} <schedule_id>"))
    return _request(ctx, sub, schedule_id=ctx.arg.split()[0])


def _toggle(ctx: SlashContext, sub: str) -> Dict[str, Any]:
    request = _schedule_id(ctx, sub)
    toggle = ctx.deps.scheduler.pause_schedule if sub == "pause" else ctx.deps.scheduler.resume_schedule
    rec = toggle(request.payload.schedule_id, room_id=ctx.room_id)
    if rec is None:
        raise ValueError(t("dispatch.unknown_schedule", ctx.locale, sid=ctx.arg))
    return ctx.note(t(f"dispatch.schedule_{sub}", ctx.locale, sid=rec["schedule_id"]), extra={"schedule": rec})


def _delete(ctx: SlashContext) -> Dict[str, Any]:
    sid = _schedule_id(ctx, "delete").payload.schedule_id
    if not ctx.deps.scheduler.delete_schedule(sid, room_id=ctx.room_id):
        raise ValueError(t("dispatch.unknown_schedule", ctx.locale, sid=sid))
    return ctx.note(t("dispatch.schedule_deleted", ctx.locale, sid=sid), extra={"deleted": True, "schedule_id": sid})


def schedule(ctx: SlashContext) -> Optional[Dict[str, Any]]:
    sub = ctx.parsed.subcommand or "list"
    if sub in ("pause", "resume"):
        return _toggle(ctx, sub)
    handler = _SUBCOMMANDS.get(sub)
    return handler(ctx) if handler is not None else None


_SUBCOMMANDS = {"list": _list, "once": _once, "cron": _cron, "delete": _delete}
_PARSER = subcommand_parser(("list", "once", "cron", "pause", "resume", "delete"), "list",
                            "list|once|cron|pause|resume|delete")


SCHEDULE = SlashCommandSpec(
    name="schedule", family="control", execution_kind="concile", insert="/schedule ",
    parser=_PARSER, handler=schedule,
    is_control=True,
    help={
        "en": {"usage": "/schedule list | once <delay|local time> <prompt> | cron \"<expr in local time>\" <prompt> | pause|resume|delete <id>", "description": "Manage persistent SQLite timers/crons in your local time zone (DST-aware), with sleep coalescing and runtime policy checks.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/schedule list | once <延遲|本地時間> <提示> | cron \"<本地時間排程>\" <提示> | pause|resume|delete <id>", "description": "以你的本地時區（含日光節約時間）管理持久化計時器／排程，具休眠合併與執行期權限檢查。", "badges": ["Concile"]},
        "de": {"usage": "/schedule list | once <Dauer|Ortszeit> <Prompt> | cron \"<Expr in Ortszeit>\" <Prompt> | pause|resume|delete <id>", "description": "Verwaltet persistente Timer/Crons in deiner lokalen Zeitzone (inkl. Sommerzeit), mit Sleep-Coalescing und Laufzeit-Rechteprüfung.", "badges": ["Concile"]},
    },
)

SPECS: Tuple[SlashCommandSpec, ...] = (SCHEDULE,)
