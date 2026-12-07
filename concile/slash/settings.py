"""Room and seat settings: `/add-dir`, `/model`, `/effort`, `/mode` and the `/plan on|off` switch."""

from __future__ import annotations

from typing import Any, Dict, Tuple

from concile.event_log import VALID_ACCESS_MODES
from concile.i18n import t
from concile.orchestrator_common import _MENTION_RE
from concile.slash.spec import SlashCommandSpec, SlashContext, named_action

_EFFORTS = ("off", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")


def add_dir(ctx: SlashContext) -> Dict[str, Any]:
    clean_dir = _MENTION_RE.sub("", ctx.arg).strip()
    if not clean_dir:
        raise ValueError(t("dispatch.syntax", ctx.locale, command='/add-dir <path>'))
    updated_room = ctx.deps.log.add_room_dir(ctx.room_id, clean_dir)
    return ctx.note(
        t("dispatch.add_dir", ctx.locale, path=clean_dir, count=len(updated_room.get("extra_dirs") or [])),
        meta={"extra_dirs": updated_room.get("extra_dirs") or []},
        extra={"extra_dirs": updated_room.get("extra_dirs") or []},
    )


def _setting_value(ctx: SlashContext, name: str, clean_arg: str) -> str:
    """The validated new value of `/model`, `/effort` or `/mode` (its first token)."""
    val = clean_arg.split()[0].strip()
    if name == "mode":
        val = val.lower()
        if val not in VALID_ACCESS_MODES:
            raise ValueError(t("dispatch.invalid_mode", ctx.locale, mode=val, valid=", ".join(sorted(VALID_ACCESS_MODES))))
    elif name == "effort":
        val = val.lower()
        if val not in _EFFORTS:
            raise ValueError(t("dispatch.syntax", ctx.locale, command="/effort <off|low|medium|high|xhigh|max|ultra>"))
    return val


def seat_setting(ctx: SlashContext) -> Dict[str, Any]:
    """`/model`, `/effort`, `/mode` `<value>` for the target seats (`/model` alone lists the seats' models)."""
    name, locale = ctx.parsed.name, ctx.locale
    clean_arg = _MENTION_RE.sub("", ctx.arg).strip()
    if not clean_arg:
        if name == "model":
            cur = ", ".join(f"@{c['handle']}={c.get('model') or 'default'}" for c in ctx.targets)
            return ctx.note(cur, meta={"model": cur}, extra={"model": cur})
        raise ValueError(t("dispatch.syntax", locale, command=f"/{name} <value>"))
    val = _setting_value(ctx, name, clean_arg)
    tset = set(ctx.target_handles)
    field_key = "access_mode" if name == "mode" else name
    updated_cfgs = []
    for cfg in ctx.room.get("seat_configs") or []:
        copy = dict(cfg)
        if copy["handle"] in tset:
            copy[field_key] = val
        updated_cfgs.append(copy)
    ctx.deps.log.ensure_room(room_id=ctx.room_id, seat_configs=updated_cfgs)
    extra_notes = []
    if name == "mode":
        for c in ctx.targets:
            pol = ctx.deps.instances.seat_access_policy(c, val, locale=locale)
            if pol.get("blocked"):
                extra_notes.append(t("dispatch.seat_unavailable", locale, seat=c["handle"], reason=pol.get("reason")))
    suffix = (" — " + "; ".join(extra_notes)) if extra_notes else ""
    return ctx.note(
        t("dispatch.set_value", locale, setting=name, seats=", ".join("@" + h for h in ctx.target_handles), value=val,
          suffix=suffix),
        meta={field_key: val},
        extra={field_key: val},
    )


def plan_mode(ctx: SlashContext) -> Dict[str, Any]:
    """`/plan on|off`: restrict the target seats to read-only, or restore their configured access."""
    action = ctx.parsed.action
    enabled = action == "plan_on"
    ctx.deps.log.set_plan_mode(ctx.room_id, ctx.target_handles, enabled)
    return ctx.note(t("slash.plan_changed", ctx.locale, action=action, seats=", ".join("@" + h for h in ctx.target_handles)),
                    meta={"plan_mode": enabled})


ADD_DIR = SlashCommandSpec(
    name="add-dir", family="inspection", execution_kind="concile", insert="/add-dir ",
    parser=named_action, handler=add_dir,
    is_control=True,
    help={
        "en": {"usage": "/add-dir <path>", "description": "Register an additional workspace directory for supported seats and attachments.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/add-dir <路徑>", "description": "為支援的成員與附件登錄額外的工作區目錄。", "badges": ["Concile"]},
        "de": {"usage": "/add-dir <Pfad>", "description": "Registriert ein zusätzliches Arbeitsverzeichnis für unterstützte Seats und Anhänge.", "badges": ["Concile"]},
    },
)

MODEL = SlashCommandSpec(
    name="model", family="inspection", execution_kind="concile", insert="/model ",
    parser=named_action, handler=seat_setting,
    is_control=True,
    help={
        "en": {"usage": "/model [model_id]", "description": "Show or switch a seat's active model.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/model [模型 ID]", "description": "檢視或切換成員使用的模型。", "badges": ["Concile"]},
        "de": {"usage": "/model [Modell-ID]", "description": "Zeigt oder wechselt das aktive Modell eines Seats.", "badges": ["Concile"]},
    },
)

EFFORT = SlashCommandSpec(
    name="effort", family="inspection", execution_kind="concile", insert="/effort ",
    parser=named_action, handler=seat_setting,
    is_control=True,
    help={
        "en": {"usage": "/effort <off|low|medium|high|xhigh|max|ultra>", "description": "Adjust a seat's reasoning effort level.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/effort <off|low|medium|high|xhigh|max|ultra>", "description": "調整成員的思考推理強度。", "badges": ["Concile"]},
        "de": {"usage": "/effort <off|low|medium|high|xhigh|max|ultra>", "description": "Ändert die Reasoning-Tiefe eines Seats.", "badges": ["Concile"]},
    },
)

MODE = SlashCommandSpec(
    name="mode", family="inspection", execution_kind="concile", insert="/mode ",
    parser=named_action, handler=seat_setting,
    is_control=True,
    help={
        "en": {"usage": "/mode <read-only|workspace-edit|full-access|turbo>", "description": "Update seat access mode and inspect effective enforceable policy.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/mode <read-only|workspace-edit|full-access|turbo>", "description": "切換存取權限模式並檢視實際可執行的安全策略。", "badges": ["Concile"]},
        "de": {"usage": "/mode <read-only|workspace-edit|full-access|turbo>", "description": "Ändert den Zugriffsmodus und zeigt die effektiv durchsetzbare Policy.", "badges": ["Concile"]},
    },
)

PLAN_ON = SlashCommandSpec(
    name="plan on", family="plan", execution_kind="concile", insert="/plan on",
    handler=plan_mode,
    is_control=True,
    help={
        "en": {"usage": "/plan on", "description": "Restrict this seat to read-only.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/plan on", "description": "將此成員限制為唯讀。", "badges": ["Concile"]},
        "de": {"usage": "/plan on", "description": "Diesen Seat auf Lesezugriff beschränken.", "badges": ["Concile"]},
    },
)

PLAN_OFF = SlashCommandSpec(
    name="plan off", family="plan", execution_kind="concile", insert="/plan off",
    handler=plan_mode,
    is_control=True,
    help={
        "en": {"usage": "/plan off", "description": "Restore configured access.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/plan off", "description": "恢復已設定的存取權限。", "badges": ["Concile"]},
        "de": {"usage": "/plan off", "description": "Konfigurierte Rechte wieder anwenden.", "badges": ["Concile"]},
    },
)

SPECS: Tuple[SlashCommandSpec, ...] = (ADD_DIR, MODEL, EFFORT, MODE, PLAN_ON, PLAN_OFF)
