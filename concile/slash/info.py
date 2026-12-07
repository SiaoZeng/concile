"""Inspection and discovery commands answered by Concile: `/diff`, `/context`, `/usage`, `/tasks`, `/skills`,
`/agents`, `/mcp`, `/hooks`."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Tuple

from concile.git_utils import DIFF_SAFETY_OPTIONS, run_git
from concile.i18n import t
from concile.log import get_logger
from concile.providers.slash_modes import HOOK_LOCATIONS, NATIVE_AGENTS_RESULT_KEY
from concile.redaction import redact_text
from concile.slash.skills import discover_workspace_skills
from concile.slash.spec import SlashCommandSpec, SlashContext, named_action

logger = get_logger(__name__)


def _yes_no(flag: Any, locale: str) -> str:
    return t("value.yes" if flag else "value.no", locale)


def diff(ctx: SlashContext) -> Dict[str, Any]:
    workspace, locale = ctx.workspace, ctx.locale
    parts_out: List[str] = []
    diff_data: Dict[str, Any] = {"workspace": workspace, "git_status": "", "diff_stat": "", "worktrees": []}
    if workspace and Path(workspace).is_dir():
        repo = ctx.deps.worktrees.inspect_repo(workspace)
        if repo.get("is_git") and repo.get("git_root"):
            gr = str(repo["git_root"])
            rc_st, out_st, _ = run_git(Path(gr), ["status", "--porcelain=v1"], timeout=15)
            rc_df, out_df, _ = run_git(Path(gr), ["diff", *DIFF_SAFETY_OPTIONS, "--stat"], timeout=15)
            diff_data["git_status"] = redact_text(out_st.decode("utf-8", errors="replace").strip()) if rc_st == 0 else ""
            diff_data["diff_stat"] = redact_text(out_df.decode("utf-8", errors="replace").strip()) if rc_df == 0 else ""
            parts_out.append(t("dispatch.diff_header", locale, workspace=gr, status=diff_data["git_status"] or t("value.clean", locale)))
            if diff_data["diff_stat"]:
                parts_out.append(diff_data["diff_stat"])
        else:
            parts_out.append(t("dispatch.diff_nongit", locale, workspace=workspace))
    else:
        parts_out.append(t("dispatch.diff_empty", locale))
    wts = ctx.deps.worktrees.list_worktrees(ctx.room_id)
    diff_data["worktrees"] = wts
    for wt in wts:
        parts_out.append(
            t("dispatch.diff_wt", locale, seat=wt["seat_handle"], state=t("value.clean" if wt["clean"] else "value.dirty", locale), count=len(wt.get("changed_files") or []))
        )
    return ctx.note("\n".join(parts_out), meta={"diff": diff_data}, extra={"diff": diff_data})


def context(ctx: SlashContext) -> Dict[str, Any]:
    log, room_id, locale, workspace = ctx.deps.log, ctx.room_id, ctx.locale, ctx.workspace
    events = log.list_events(room_id, limit=500)
    sessions = list(log.list_seat_sessions(room_id).values())
    goals = ctx.deps.ledger.list_goals(room_id, open_only=True)
    atts = ctx.deps.attachments.list_attachments(room_id)
    extra_dirs = list(ctx.room.get("extra_dirs") or [])
    ctx_data = {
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
        t("dispatch.context", locale, **ctx_data),
        t("dispatch.workspace", locale, workspace=workspace or "—") + (t("dispatch.extra_dirs", locale, paths=", ".join(extra_dirs)) if extra_dirs else ""),
    ]
    for s in ctx_data["sessions"]:
        lines.append(f"- @{s['seat']}: seq={s['last_projected_seq']} thread=`{s['thread_id'] or 'new'}`")
    return ctx.note("\n".join(lines), meta={"context": ctx_data}, extra={"context": ctx_data})


def usage(ctx: SlashContext) -> Dict[str, Any]:
    locale = ctx.locale
    sessions = list(ctx.deps.log.list_seat_sessions(ctx.room_id).values())
    goals = ctx.deps.ledger.list_goals(ctx.room_id, open_only=False, limit=20)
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
    lines = [t("dispatch.usage", locale)]
    for s in sessions:
        lu = s.get("last_usage") or {}
        if lu:
            cost = f"${lu['cost_usd']:.4f}" if isinstance(lu.get("cost_usd"), (int, float)) else "—"
            lines.append(t("dispatch.seat_usage", locale, seat=s["seat_handle"], tokens=lu.get("total_tokens", "—"), cost=cost))
    for g in usage_summary["goals"][:5]:
        lines.append(
            f"- Goal `{g['goal_id']}` (@{g['seat']}, {g['status']}): "
            f"{g['used_tokens']} tokens · ${float(g['used_usd']):.4f} · {g['used_seconds']}s"
        )
    if len(lines) == 1:
        lines.append(t("dispatch.usage_empty", locale))
    return ctx.note("\n".join(lines), meta={"usage": usage_summary}, extra={"usage": usage_summary})


def tasks(ctx: SlashContext) -> Dict[str, Any]:
    room_id = ctx.room_id
    runs = ctx.deps.log.list_active_runs(room_id=room_id, limit=None)
    goals = ctx.deps.ledger.list_open_goals(room_id=room_id)
    wfs = ctx.deps.workflows.list_workflows(room_id, open_only=True, limit=None)
    scheds = ctx.deps.scheduler.list_schedules(room_id=room_id, status="active", limit=None)
    tasks_data = {"active_runs": runs, "open_goals": goals, "active_workflows": wfs, "active_schedules": scheds}
    lines = [t("dispatch.tasks", ctx.locale, runs=len(runs), goals=len(goals), workflows=len(wfs), schedules=len(scheds))]
    for g in goals:
        lines.append(f"- Goal `{g['goal_id']}` (@{g['seat_handle']}): {g['status']} — {g['objective'][:80]}")
    for w in wfs:
        lines.append(f"- Workflow `{w['workflow_id']}` ({w['kind']}): {w['status']} step {w['current_step_index']}/{len(w['steps'])}")
    for sc in scheds:
        lines.append(f"- Schedule `{sc['schedule_id']}` (@{sc['seat_handle']}): {sc['kind']} `{sc['expr']}`")
    return ctx.note("\n".join(lines), meta={"tasks": True}, extra={"tasks": tasks_data})


def skills(ctx: SlashContext) -> Dict[str, Any]:
    ws_skills = discover_workspace_skills(ctx.workspace)
    lines = [t("dispatch.skills", ctx.locale, count=len(ws_skills))] + [
        f"- `/{sk['name']}` ({sk['origin']}): {sk['description']}" for sk in ws_skills[:30]
    ]
    return ctx.note("\n".join(lines), extra={"skills": ws_skills})


def _native_agents(ctx: SlashContext) -> List[Dict[str, Any]]:
    """The subagents of the first agent-discovery instance (none when it has none or its listing fails)."""
    list_agents = getattr(ctx.deps.instances.default_adapter_with(lambda c: c.agent_discovery), "list_agents", None)
    if list_agents is None:
        return []
    try:
        return list_agents()
    except Exception:
        logger.debug("catalog provider call failed; using the default", exc_info=True)
        return []


def agents(ctx: SlashContext) -> Dict[str, Any]:
    native_agents = _native_agents(ctx)
    seats = ctx.room.get("seat_configs") or []
    seats_desc = [f"- @{c['handle']} ({c.get('provider')}, model={c.get('model')}, enabled={c.get('enabled')})" for c in seats]
    ag_desc = [f"- agy agent `{a['name']}`: {a.get('description', '')}" for a in (native_agents or [])[:20]]
    lines = [t("dispatch.agents", ctx.locale)] + seats_desc + ([t("dispatch.native_agents", ctx.locale)] + ag_desc if ag_desc else [])
    return ctx.note("\n".join(lines), extra={"seats": seats, NATIVE_AGENTS_RESULT_KEY: native_agents})


def mcp(ctx: SlashContext) -> Dict[str, Any]:
    lines = [t("dispatch.mcp", ctx.locale)]
    mcp_map: Dict[str, Any] = {}
    for cfg in ctx.room.get("seat_configs") or []:
        pol = ctx.deps.instances.seat_access_policy(
            cfg,
            cfg.get("access_mode") or ctx.room.get("default_access_mode") or "read-only",
            locale=ctx.locale,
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
    return ctx.note("\n".join(lines), extra={"mcp": mcp_map})


def hooks(ctx: SlashContext) -> Dict[str, Any]:
    hooks_found: List[str] = []
    if ctx.workspace:
        ws = Path(ctx.workspace)
        hooks_found = [str(ws / rel) for rel in HOOK_LOCATIONS if (ws / rel).exists()]
    locale = ctx.locale
    line = t("dispatch.hooks", locale, bridge=_yes_no(ctx.deps.instances.approvals_enabled, locale),
             worktrees=_yes_no(ctx.deps.worktrees.is_enabled(), locale), paths=", ".join(hooks_found) or "—")
    return ctx.note(line, extra={"hooks": hooks_found})


DIFF = SlashCommandSpec(
    name="diff", family="inspection", execution_kind="concile", insert="/diff",
    parser=named_action, handler=diff,
    is_control=True,
    help={
        "en": {"usage": "/diff", "description": "Inspect current Git/workspace diff summary without starting a model turn.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/diff", "description": "檢視目前 Git／工作區差異摘要（不觸發模型回合）。", "badges": ["Concile"]},
        "de": {"usage": "/diff", "description": "Zeigt die aktuelle Git-/Workspace-Diff-Übersicht ohne Modell-Turn.", "badges": ["Concile"]},
    },
)

CONTEXT = SlashCommandSpec(
    name="context", family="inspection", execution_kind="concile", insert="/context",
    parser=named_action, handler=context,
    is_control=True,
    help={
        "en": {"usage": "/context", "description": "Inspect room context projection cursors, active sessions, and attachments.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/context", "description": "檢視房間上下文投射進度、工作階段與附件摘要。", "badges": ["Concile"]},
        "de": {"usage": "/context", "description": "Zeigt Kontext-Cursor, aktive Sessions und Anhänge des Raums.", "badges": ["Concile"]},
    },
)

USAGE = SlashCommandSpec(
    name="usage", family="inspection", execution_kind="concile", insert="/usage",
    parser=named_action, handler=usage,
    is_control=True,
    help={
        "en": {"usage": "/usage", "description": "Show token usage, cost, and rate-limit telemetry per seat and goal.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/usage", "description": "顯示各成員與目標的 Token 用量、費用與速率限制遙測。", "badges": ["Concile"]},
        "de": {"usage": "/usage", "description": "Zeigt Token-Verbrauch, Kosten und Rate-Limit-Telemetrie je Seat und Goal.", "badges": ["Concile"]},
    },
)

TASKS = SlashCommandSpec(
    name="tasks", family="inspection", execution_kind="concile", insert="/tasks",
    parser=named_action, handler=tasks,
    is_control=True,
    help={
        "en": {"usage": "/tasks", "description": "List running runs, open goals, pending interactions, workflows, and schedules.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/tasks", "description": "列出執行中的回合、進行中目標、待處理互動、工作流程與排程。", "badges": ["Concile"]},
        "de": {"usage": "/tasks", "description": "Listet aktive Läufe, offene Goals, Interaktionen, Workflows und Schedules.", "badges": ["Concile"]},
    },
)

SKILLS = SlashCommandSpec(
    name="skills", family="discovery", execution_kind="concile", insert="/skills",
    parser=named_action, handler=skills,
    is_control=True,
    help={
        "en": {"usage": "/skills", "description": "List discovered workspace, Codex, and Hermes skills.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/skills", "description": "列出偵測到的工作區、Codex 與 Hermes Skills。", "badges": ["Concile"]},
        "de": {"usage": "/skills", "description": "Listet erkannte Workspace-, Codex- und Hermes-Skills auf.", "badges": ["Concile"]},
    },
)

AGENTS = SlashCommandSpec(
    name="agents", family="discovery", execution_kind="concile", insert="/agents",
    parser=named_action, handler=agents,
    is_control=True,
    help={
        "en": {"usage": "/agents", "description": "List configured seats, subagents, and `agy agents` discovery.", "badges": ["Concile", "AGY native"]},
        "zh-TW": {"usage": "/agents", "description": "列出房間成員、子代理與 `agy agents` 探索結果。", "badges": ["Concile", "AGY 原生"]},
        "de": {"usage": "/agents", "description": "Listet konfigurierte Seats, Subagenten und `agy agents` auf.", "badges": ["Concile", "AGY nativ"]},
    },
)

MCP = SlashCommandSpec(
    name="mcp", family="discovery", execution_kind="concile", insert="/mcp",
    parser=named_action, handler=mcp,
    is_control=True,
    help={
        "en": {"usage": "/mcp", "description": "Inspect MCP server exposure and read-only MCP enforcement per seat.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/mcp", "description": "檢視各成員的 MCP 伺服器狀態與唯讀封鎖策略。", "badges": ["Concile"]},
        "de": {"usage": "/mcp", "description": "Zeigt MCP-Server-Status und Read-Only-MCP-Durchsetzung pro Seat.", "badges": ["Concile"]},
    },
)

HOOKS = SlashCommandSpec(
    name="hooks", family="discovery", execution_kind="concile", insert="/hooks",
    parser=named_action, handler=hooks,
    is_control=True,
    help={
        "en": {"usage": "/hooks", "description": "Inspect active hooks and safety guards for the current workspace.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/hooks", "description": "檢視目前工作區啟用的 Hooks 與安全防護。", "badges": ["Concile"]},
        "de": {"usage": "/hooks", "description": "Zeigt aktive Hooks und Sicherheitsregeln im aktuellen Workspace.", "badges": ["Concile"]},
    },
)

SPECS: Tuple[SlashCommandSpec, ...] = (DIFF, CONTEXT, USAGE, TASKS, SKILLS, AGENTS, MCP, HOOKS)
