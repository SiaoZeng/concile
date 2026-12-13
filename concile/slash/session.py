"""Session commands: `/fork`, `/rewind`, `/clear`, `/steer` (answered by Concile) and `/compact`, `/btw`."""

from __future__ import annotations

import hashlib
from typing import Any, Dict, Optional, Tuple

from concile.i18n import t
from concile.log import get_logger
from concile.orchestrator_common import _MENTION_RE
from concile.providers import registry
from concile.providers.drivers import ROOM_FORK_PENDING_TRANSPORT
from concile.redaction import redact_text
from concile.slash.spec import SlashArgs, SlashCommandSpec, SlashContext, invalid, named_action
from concile.workspace_evidence import rewind_patch

logger = get_logger(__name__)

_REWIND_CHAT = frozenset({"chat", "history", "chat_only", "history_only"})
_REWIND_FILES = frozenset({"files", "all", "chat_and_files", "history_and_files", "+files"})


def parse_rewind(_name: str, arg: str) -> SlashArgs:
    """`/rewind [seq] [chat|files]`."""
    target_seq: Optional[int] = None
    scope = "chat_only"
    for tok in (arg or "").strip().split():
        low = tok.lower()
        if low in _REWIND_CHAT:
            scope = "chat_only"
        elif low in _REWIND_FILES:
            scope = "chat_and_files"
        elif tok.isdigit():
            target_seq = int(tok)
        else:
            return invalid(f"Unrecognized `/rewind` argument `{tok}`. Use `/rewind [seq] [chat|files]`.", arg=arg)
    return SlashArgs(arg=arg, action="rewind", subcommand=scope, params={"target_seq": target_seq, "rewind_scope": scope})


def steer(ctx: SlashContext) -> Dict[str, Any]:
    clean_steer = _MENTION_RE.sub("", ctx.arg).strip()
    if not clean_steer:
        raise ValueError(t("dispatch.syntax", ctx.locale, command='/steer <guidance>'))
    res = ctx.deps.steering.steer_seat(ctx.room_id, clean_steer, seat_handle=ctx.targets[0]["handle"])
    return {
        "run_id": str(res.get("run_id") or ""),
        "round_id": "",
        "room_id": ctx.room_id,
        "targets": [str(res.get("seat_handle") or ctx.targets[0]["handle"])],
        "question_event_id": str(res.get("event_id") or ""),
        "steer": res,
        "run": None,
    }


def _fork_seat(ctx: SlashContext, child_room: str, cfg: Dict[str, Any], session: Dict[str, Any],
               forked_threads: Dict[str, str]) -> str:
    """Carry one seat's provider session into the forked room; returns its fork status."""
    log, instances = ctx.deps.log, ctx.deps.instances
    handle = cfg["handle"]
    parent_tid = session.get("external_thread_id") or ""
    if not parent_tid:
        return "history_only"
    room_fork = instances.seat_room_fork(cfg)
    if room_fork == "on_next_turn":
        log.upsert_seat_session(child_room, handle, transport=ROOM_FORK_PENDING_TRANSPORT)
        log.update_seat_session_meta(child_room, handle, parent_thread_id=parent_tid)
        return "pending_first_turn"
    if room_fork != "immediate":
        return "history_only"
    try:
        new_tid = registry.fork_session(instances.seat_instance(cfg), parent_tid, model=cfg.get("model"))
        if not isinstance(new_tid, str) or not new_tid.strip() or new_tid.strip() == parent_tid:
            raise ValueError(t("session.fork_unconfirmed", ctx.locale))
        log.upsert_seat_session(child_room, handle, external_thread_id=new_tid,
                                transport=session.get("transport") or cfg["provider"])
        log.update_seat_session_meta(child_room, handle, parent_thread_id=parent_tid)
    except Exception as exc:
        logger.debug("native session fork failed", exc_info=True)
        log.append_event(child_room, author_seat="user", kind="system_note",
                         content=t("slash.fork_failed", ctx.locale, seat=handle, detail=redact_text(str(exc))[:300]))
        return "failed"
    forked_threads[handle] = new_tid
    return "forked"


def fork(ctx: SlashContext) -> Dict[str, Any]:
    log, instances, room_id, locale = ctx.deps.log, ctx.deps.instances, ctx.room_id, ctx.locale
    selected_sessions = [(cfg, log.get_seat_session(room_id, cfg["handle"]) or {}) for cfg in ctx.targets]
    for cfg, session in selected_sessions:
        if (instances.seat_room_fork(cfg) == "immediate" and session.get("external_thread_id")
                and not registry.can_fork_session(instances.seat_instance(cfg))):
            raise ValueError(t("slash.fork_unavailable", locale, seat=cfg["handle"]))
    clean_fork_title = _MENTION_RE.sub("", ctx.arg).strip() or None
    forked = log.fork_room(room_id, title=clean_fork_title)
    forked_threads: Dict[str, str] = {}
    fork_status = {cfg["handle"]: _fork_seat(ctx, forked["room_id"], cfg, session, forked_threads)
                   for cfg, session in selected_sessions}
    ev = log.append_event(
        forked["room_id"],
        author_seat="user",
        kind="system_note",
        content=t("slash.fork_created", locale, parent=room_id, seq=forked.get("parent_event_seq", 0), child=forked["room_id"]) + "\n" + "\n".join(f"@{h}: {t('slash.fork_status_' + status, locale)}" for h, status in fork_status.items()),
        metadata={"fork": True, "parent_room_id": room_id, "forked_threads": forked_threads, "fork_status": fork_status},
    )
    return {
        "run_id": "",
        "round_id": "",
        "room_id": forked["room_id"],
        "targets": ctx.target_handles,
        "forked_room": forked,
        "forked_threads": forked_threads,
        "fork_status": fork_status,
        "question_event_id": ev["event_id"],
        "run": None,
    }


def rewind(ctx: SlashContext) -> Dict[str, Any]:
    log, room_id, locale, workspace = ctx.deps.log, ctx.room_id, ctx.locale, ctx.workspace
    req_seq = ctx.parsed.params.get("target_seq")
    scope = str(ctx.parsed.params.get("rewind_scope") or "chat_only")
    events = log.list_events(room_id, limit=500)
    if isinstance(req_seq, int):
        target_seq = max(0, req_seq)
    else:
        q_seqs = [int(e["seq"]) for e in events if e.get("kind") == "question"]
        anchor_seq = q_seqs[-1] if q_seqs else (int(events[-1]["seq"]) if events else 0)
        prev_room_seqs = [int(e["seq"]) for e in events if int(e["seq"]) < anchor_seq]
        target_seq = prev_room_seqs[-1] if prev_room_seqs else 0
    preview = log.rewind_preview(room_id, target_seq, workspace)
    to_remove = preview["count"]
    patch = rewind_patch(workspace, preview["base_head"])
    git_verified = patch is not None
    patch_hash = hashlib.sha256(patch[2]).hexdigest() if patch else ""
    options = ["confirm_chat_only", "confirm_chat_and_files", "cancel"] if git_verified else ["confirm_chat_only", "cancel"]
    inter = ctx.deps.ledger.create_interaction(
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
    note = t("dispatch.rewind_preview", locale, seq=target_seq, count=to_remove,
             files=t("value.yes" if git_verified else "value.no", locale), interaction=inter["interaction_id"])
    return ctx.note(note, meta={"rewind_preview": True, "interaction_id": inter["interaction_id"]},
                    extra={"interaction": inter})


def clear(ctx: SlashContext) -> Dict[str, Any]:
    log, parsed = ctx.deps.log, ctx.parsed
    if parsed.leading_mentions or ctx.explicit_targets or _MENTION_RE.search(str(parsed.raw_prompt or "")):
        for h in ctx.target_handles:
            log.clear_seat_session(ctx.room_id, h)
        cleared_desc = ", ".join(f"@{h}" for h in ctx.target_handles)
    else:
        log.clear_seat_sessions(ctx.room_id)
        cleared_desc = t("dispatch.all", ctx.locale)
    return ctx.note(t("dispatch.clear", ctx.locale, seats=cleared_desc), meta={"cleared": cleared_desc})


FORK = SlashCommandSpec(
    name="fork", family="session", execution_kind="concile", insert="/fork ",
    parser=named_action, handler=fork,
    is_control=True,
    help={
        "en": {"usage": "/fork [title]", "description": "Fork room and supported provider threads with lineage metadata.", "badges": ["Concile", "Codex native", "Claude native"]},
        "zh-TW": {"usage": "/fork [標題]", "description": "分支房間與支援的供應商對話（保留來源譜系）。", "badges": ["Concile", "Codex 原生", "Claude 原生"]},
        "de": {"usage": "/fork [Titel]", "description": "Zweigt Raum und unterstützte Provider-Threads mit Herkunft ab.", "badges": ["Concile", "Codex nativ", "Claude nativ"]},
    },
)

REWIND = SlashCommandSpec(
    name="rewind", family="session", execution_kind="concile", insert="/rewind ",
    parser=parse_rewind, handler=rewind,
    is_control=True,
    help={
        "en": {"usage": "/rewind [seq] [chat|files]", "description": "Preview and confirm scope-transparent rewind (History only vs. History + Files).", "badges": ["Concile"]},
        "zh-TW": {"usage": "/rewind [序號] [chat|files]", "description": "預覽並確認範圍透明的回退（僅對話紀錄 vs. 對話紀錄 + 檔案）。", "badges": ["Concile"]},
        "de": {"usage": "/rewind [Seq] [chat|files]", "description": "Vorschau und Bestätigung für Scope-transparentes Rewind (Nur Verlauf vs. Verlauf + Dateien).", "badges": ["Concile"]},
    },
)

CLEAR = SlashCommandSpec(
    name="clear", family="session", execution_kind="concile", insert="/clear",
    parser=named_action, handler=clear,
    is_control=True,
    help={
        "en": {"usage": "/clear [@seat]", "description": "Reset external provider session binding cleanly for fresh context.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/clear [@seat]", "description": "清除外部供應商工作階段綁定以重新開始上下文。", "badges": ["Concile"]},
        "de": {"usage": "/clear [@seat]", "description": "Setzt externe Provider-Session-Bindungen sauber für frischen Kontext zurück.", "badges": ["Concile"]},
    },
)

_MANDATE_COMPACT = (
    "COMPACT MODE (`/compact`): Summarize the essential decisions, verified facts, open issues, and current "
    "project state concisely so the shared context stays crisp."
)

COMPACT = SlashCommandSpec(
    name="compact", family="session", execution_kind="native", insert="/compact",
    mandate=_MANDATE_COMPACT,
    help={
        "en": {"usage": "/compact [focus]", "description": "Summarize context and free memory (native on Codex thread/compact/start and AGY over agy acp; other seats get a summary prompt).", "badges": ["Codex native", "AGY acp native"]},
        "zh-TW": {"usage": "/compact [焦點]", "description": "壓縮摘要上下文並釋放記憶空間（Codex thread/compact/start 與 AGY 經 agy acp 為原生；其他成員改用摘要提示）。", "badges": ["Codex 原生", "AGY acp 原生"]},
        "de": {"usage": "/compact [Fokus]", "description": "Kontext zusammenfassen und Speicher freigeben (nativ bei Codex thread/compact/start und AGY über agy acp; andere Seats erhalten einen Zusammenfassungs-Prompt).", "badges": ["Codex nativ", "AGY acp nativ"]},
    },
)

_MANDATE_BTW = (
    "SIDE QUESTION (`/btw`, READ-ONLY): Answer this brief side question concisely without editing, creating, "
    "or deleting any files, running mutating commands, or altering active goals or Autopilot state."
)

BTW = SlashCommandSpec(
    name="btw", family="session", execution_kind="concile", insert="/btw ",
    mandate=_MANDATE_BTW,
    help={
        "en": {"usage": "/btw <quick question>", "description": "Quick side question without interrupting active Autopilot or goals.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/btw <快速提問>", "description": "快速旁白提問，不中斷進行中的自動駕駛或目標。", "badges": ["Concile"]},
        "de": {"usage": "/btw <Rückfrage>", "description": "Kurze Seitenfrage, ohne laufenden Autopilot oder aktive Ziele zu unterbrechen.", "badges": ["Concile"]},
    },
)

STEER = SlashCommandSpec(
    name="steer", family="control", execution_kind="native", insert="/steer ",
    parser=named_action, handler=steer, native_only=True,
    is_control=True, requires_single_seat=True,
    help={
        "en": {"usage": "/steer <guidance>", "description": "Mid-turn live steering for running Codex, Antigravity, Pi, or OpenCode turns.", "badges": ["Codex native", "AGY native", "Pi native"]},
        "zh-TW": {"usage": "/steer <引導>", "description": "即時引導執行中的 Codex、Antigravity、Pi 或 OpenCode 回合。", "badges": ["Codex 原生", "AGY 原生", "Pi 原生"]},
        "de": {"usage": "/steer <Hinweis>", "description": "Live-Steering für laufende Codex-, Antigravity-, Pi- oder OpenCode-Turns.", "badges": ["Codex nativ", "AGY nativ", "Pi nativ"]},
    },
)

SPECS: Tuple[SlashCommandSpec, ...] = (FORK, REWIND, CLEAR, COMPACT, BTW, STEER)
