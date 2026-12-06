"""Declarative capability & slash-command registry, parser, discovery, and provider adapters.

Single source of truth for Concile's parser, orchestrator pre-dispatch validation, and UI
command palette (Spec v2 P1-C2, P1-C3, P0-A1, D2, D4):
- Four explicit execution kinds: `native`, `concile`, `prompt_template`, `native_ui_only`.
- Control commands (`is_control=True`) NEVER fall back to `prompt_template`.
- Dynamic discovery from workspace skills (`.agents/skills`, `.claude/skills`, `.codex/skills`,
  `~/.hermes/skills`), Codex `skills/list`, `agy agents`, and ACP `available_commands_update`,
  with deterministic collision disambiguation so built-in control commands cannot be shadowed.
- Trilingual metadata (`en`, `zh-TW`, `de`).
"""

from __future__ import annotations

import math
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from concile.i18n import DEFAULT_LOCALE, normalize_locale
from concile.log import get_logger
from concile.providers.compat import bundled_min_versions

logger = get_logger(__name__)

# Leading optional `@mentions` followed by `/command [rest]`
_SLASH_RE = re.compile(
    r"^(?P<mentions>(?:@[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._-]{0,63}\s+)*)/(?P<cmd>[a-z][a-z0-9_:-]{0,63})(?:\s+(?P<arg>[\s\S]*))?$",
    re.IGNORECASE,
)
_MENTION_TOKEN_RE = re.compile(r"@([A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._-]{0,63})")
_GOAL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,95}$")
_GOAL_RESERVED_SUBCOMMANDS = frozenset({"status", "pause", "resume", "clear", "budget"})
_TOKEN_QTY_RE = re.compile(r"^(?P<num>\d+(?:\.\d+)?)(?P<unit>[km])?$", re.IGNORECASE)
_TIME_QTY_RE = re.compile(r"^(?P<num>\d+(?:\.\d+)?)(?P<unit>[smh])?$", re.IGNORECASE)

VALID_EXECUTION_KINDS = frozenset({"native", "concile", "prompt_template", "native_ui_only"})

# Commands expanded natively by `agy --print` when slash expansion is enabled.
AGY_NATIVE_SLASH = frozenset({
    "goal",
    "plan",
    "grill-me",
    "compact",
    "boost",
    "teamwork",
    "swarm",
    "learn",
})

# CLI-internal AGY commands that run as single `--print` probes (P1-C4 / S3).
AGY_CLI_INTERNAL_SLASH = frozenset({"model", "usage"})

# Native desktop/TUI menu commands that MUST NEVER execute headless (Spec v2 §1.2, P1-C3).
NATIVE_UI_ONLY_SLASH = frozenset({"login", "logout", "keybindings", "config"})

# Standalone slash tokens that `agy --print` expands anywhere in its scanned input (ignoring file paths like `/a/b/plan.md`).
_AGY_EMBEDDED_SLASH_RE = re.compile(
    r"(?:^|[\s\[(\"':`])/(goal|plan|grill-me|compact|boost|teamwork|swarm|learn|schedule|browser)\b(?![./_-])",
    re.IGNORECASE | re.MULTILINE,
)


def find_embedded_agy_slash(text: str) -> Optional[str]:
    """Return the first standalone AGY slash command token embedded inside `text`, or None for plain text/paths."""
    if not text:
        return None
    m = _AGY_EMBEDDED_SLASH_RE.search(text)
    return f"/{m.group(1).lower()}" if m else None


# Extended timeouts for autonomous long-horizon slash commands.
LONG_HORIZON_SLASH = frozenset({"goal", "teamwork", "swarm", "boost"})

# ---------------------------------------------------------------------------
# Declarative Command Registry (Single Source of Truth · P1-C2 / P1-C3)
# ---------------------------------------------------------------------------

_EXEC_KIND_BADGE_LABELS: Dict[str, Dict[str, str]] = {
    "en": {
        "native": "Native",
        "concile": "Concile",
        "prompt_template": "Prompt Template",
        "native_ui_only": "Native UI Only",
    },
    "zh-TW": {
        "native": "原生",
        "concile": "Concile",
        "prompt_template": "提示模板",
        "native_ui_only": "僅限原生介面",
    },
    "de": {
        "native": "Nativ",
        "concile": "Concile",
        "prompt_template": "Prompt-Vorlage",
        "native_ui_only": "Nur native UI",
    },
}

# Minimum supported CLI versions, single-sourced in `concile/providers/compat.json` (plan A.5).
_PROVIDER_MIN_VERSIONS: Dict[str, str] = bundled_min_versions()

_COMMAND_SPECS: List[Dict[str, Any]] = [
    # --- Goal lifecycle & budget ---
    {
        "name": "goal",
        "family": "goal",
        "origin": "builtin",
        "execution_kind": "native",
        "is_control": False,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {
            "codex": "native",
            "antigravity": "native",
            "claude": "native",
            "opencode": "prompt_template",
            "pi": "prompt_template",
            "hermes": "prompt_template",
        },
        "insert": "/goal ",
        "i18n": {
            "en": {
                "usage": "/goal <objective>",
                "description": "Autonomous long-running mode with durable ledger & budget (Codex/AGY/Claude native · unlimited while active).",
                "badges": ["AGY native", "Codex native", "Claude native"],
            },
            "zh-TW": {
                "usage": "/goal <目標>",
                "description": "自主長時執行模式，具持久帳本與預算控制（Codex / AGY / Claude 原生 · 執行中不限時）。",
                "badges": ["AGY 原生", "Codex 原生", "Claude 原生"],
            },
            "de": {
                "usage": "/goal <Ziel>",
                "description": "Autonomer Langläufer mit dauerhaftem Ledger & Budget (Codex/AGY/Claude nativ · unbegrenzt solange aktiv).",
                "badges": ["AGY nativ", "Codex nativ", "Claude nativ"],
            },
        },
    },
    {
        "name": "goal status",
        "family": "goal",
        "origin": "builtin",
        "execution_kind": "concile",
        "is_control": True,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "native", "antigravity": "concile", "claude": "concile"},
        "insert": "/goal status",
        "i18n": {
            "en": {"usage": "/goal status", "description": "Inspect durable goal state and remaining budget without starting an LLM turn.", "badges": ["Concile", "Codex native"]},
            "zh-TW": {"usage": "/goal status", "description": "查詢目標狀態與剩餘預算（不觸發模型回合）。", "badges": ["Concile", "Codex 原生"]},
            "de": {"usage": "/goal status", "description": "Prüft Zielstatus und Restbudget ohne Modell-Turn.", "badges": ["Concile", "Codex nativ"]},
        },
    },
    {
        "name": "goal clear",
        "family": "goal",
        "origin": "builtin",
        "execution_kind": "native",
        "is_control": True,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "native", "claude": "concile"},
        "insert": "/goal clear",
        "i18n": {
            "en": {"usage": "/goal clear", "description": "End/clear an active goal while retaining full audit history.", "badges": ["Codex native", "Concile"]},
            "zh-TW": {"usage": "/goal clear", "description": "結束並清除目前目標（保留完整稽核紀錄）。", "badges": ["Codex 原生", "Concile"]},
            "de": {"usage": "/goal clear", "description": "Beendet/löscht ein aktives Ziel unter Erhalt des Auditverlaufs.", "badges": ["Codex nativ", "Concile"]},
        },
    },
    # --- Session family ---
    {
        "name": "fork",
        "family": "session",
        "origin": "builtin",
        "execution_kind": "concile",
        "is_control": True,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "native", "claude": "native", "opencode": "concile", "pi": "concile", "antigravity": "concile", "hermes": "concile"},
        "insert": "/fork ",
        "i18n": {
            "en": {"usage": "/fork [title]", "description": "Fork room and supported provider threads with lineage metadata.", "badges": ["Concile", "Codex native", "Claude native"]},
            "zh-TW": {"usage": "/fork [標題]", "description": "分支房間與支援的供應商對話（保留來源譜系）。", "badges": ["Concile", "Codex 原生", "Claude 原生"]},
            "de": {"usage": "/fork [Titel]", "description": "Zweigt Raum und unterstützte Provider-Threads mit Herkunft ab.", "badges": ["Concile", "Codex nativ", "Claude nativ"]},
        },
    },
    {
        "name": "rewind",
        "family": "session",
        "origin": "builtin",
        "execution_kind": "concile",
        "is_control": True,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "concile", "antigravity": "concile", "claude": "concile", "opencode": "concile", "pi": "concile", "hermes": "concile"},
        "insert": "/rewind ",
        "i18n": {
            "en": {"usage": "/rewind [seq] [chat|files]", "description": "Preview and confirm scope-transparent rewind (History only vs. History + Files).", "badges": ["Concile"]},
            "zh-TW": {"usage": "/rewind [序號] [chat|files]", "description": "預覽並確認範圍透明的回退（僅對話紀錄 vs. 對話紀錄 + 檔案）。", "badges": ["Concile"]},
            "de": {"usage": "/rewind [Seq] [chat|files]", "description": "Vorschau und Bestätigung für Scope-transparentes Rewind (Nur Verlauf vs. Verlauf + Dateien).", "badges": ["Concile"]},
        },
    },
    {
        "name": "clear",
        "family": "session",
        "origin": "builtin",
        "execution_kind": "concile",
        "is_control": True,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "concile", "antigravity": "concile", "claude": "concile", "opencode": "concile", "pi": "concile", "hermes": "concile"},
        "insert": "/clear",
        "i18n": {
            "en": {"usage": "/clear [@seat]", "description": "Reset external provider session binding cleanly for fresh context.", "badges": ["Concile"]},
            "zh-TW": {"usage": "/clear [@seat]", "description": "清除外部供應商工作階段綁定以重新開始上下文。", "badges": ["Concile"]},
            "de": {"usage": "/clear [@seat]", "description": "Setzt externe Provider-Session-Bindungen sauber für frischen Kontext zurück.", "badges": ["Concile"]},
        },
    },
    {
        "name": "compact",
        "family": "session",
        "origin": "builtin",
        "execution_kind": "native",
        "is_control": False,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"antigravity": "native", "codex": "native", "claude": "prompt_template", "opencode": "prompt_template", "pi": "prompt_template", "hermes": "prompt_template"},
        "insert": "/compact",
        "i18n": {
            "en": {"usage": "/compact [focus]", "description": "Summarize context and free memory (AGY native + Codex thread/compact/start).", "badges": ["AGY native", "Codex native"]},
            "zh-TW": {"usage": "/compact [焦點]", "description": "壓縮摘要上下文並釋放記憶空間（AGY 原生 + Codex thread/compact/start）。", "badges": ["AGY 原生", "Codex 原生"]},
            "de": {"usage": "/compact [Fokus]", "description": "Kontext zusammenfassen und Speicher freigeben (AGY nativ + Codex thread/compact/start).", "badges": ["AGY nativ", "Codex nativ"]},
        },
    },
    {
        "name": "btw",
        "family": "session",
        "origin": "builtin",
        "execution_kind": "concile",
        "is_control": False,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "concile", "antigravity": "concile", "claude": "concile", "opencode": "concile", "pi": "concile", "hermes": "concile"},
        "insert": "/btw ",
        "i18n": {
            "en": {"usage": "/btw <quick question>", "description": "Quick side question without interrupting active Autopilot or goals.", "badges": ["Concile"]},
            "zh-TW": {"usage": "/btw <快速提問>", "description": "快速旁白提問，不中斷進行中的自動駕駛或目標。", "badges": ["Concile"]},
            "de": {"usage": "/btw <Rückfrage>", "description": "Kurze Seitenfrage, ohne laufenden Autopilot oder aktive Ziele zu unterbrechen.", "badges": ["Concile"]},
        },
    },
    # --- Control & Automation ---
    {
        "name": "steer",
        "family": "control",
        "origin": "builtin",
        "execution_kind": "native",
        "is_control": True,
        "requires_single_seat": True,
        "required_access": "any",
        "provider_modes": {"codex": "native", "antigravity": "native", "pi": "native", "opencode": "native", "acp": "native", "hermes_acp": "native"},
        "insert": "/steer ",
        "i18n": {
            "en": {"usage": "/steer <guidance>", "description": "Mid-turn live steering for running Codex, Antigravity, Pi, or OpenCode turns.", "badges": ["Codex native", "AGY native", "Pi native"]},
            "zh-TW": {"usage": "/steer <引導>", "description": "即時引導執行中的 Codex、Antigravity、Pi 或 OpenCode 回合。", "badges": ["Codex 原生", "AGY 原生", "Pi 原生"]},
            "de": {"usage": "/steer <Hinweis>", "description": "Live-Steering für laufende Codex-, Antigravity-, Pi- oder OpenCode-Turns.", "badges": ["Codex nativ", "AGY nativ", "Pi nativ"]},
        },
    },
    {
        "name": "schedule",
        "family": "control",
        "origin": "builtin",
        "execution_kind": "concile",
        "is_control": True,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "concile", "antigravity": "concile", "claude": "concile", "opencode": "concile", "pi": "concile", "hermes": "concile"},
        "insert": "/schedule ",
        "i18n": {
            "en": {"usage": "/schedule list | once <delay|local time> <prompt> | cron \"<expr in local time>\" <prompt> | pause|resume|delete <id>", "description": "Manage persistent SQLite timers/crons in your local time zone (DST-aware), with sleep coalescing and runtime policy checks.", "badges": ["Concile"]},
            "zh-TW": {"usage": "/schedule list | once <延遲|本地時間> <提示> | cron \"<本地時間排程>\" <提示> | pause|resume|delete <id>", "description": "以你的本地時區（含日光節約時間）管理持久化計時器／排程，具休眠合併與執行期權限檢查。", "badges": ["Concile"]},
            "de": {"usage": "/schedule list | once <Dauer|Ortszeit> <Prompt> | cron \"<Expr in Ortszeit>\" <Prompt> | pause|resume|delete <id>", "description": "Verwaltet persistente Timer/Crons in deiner lokalen Zeitzone (inkl. Sommerzeit), mit Sleep-Coalescing und Laufzeit-Rechteprüfung.", "badges": ["Concile"]},
        },
    },
    {
        "name": "browser",
        "family": "control",
        "origin": "builtin",
        "execution_kind": "prompt_template",
        "is_control": False,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"antigravity": "native", "codex": "prompt_template", "claude": "prompt_template", "opencode": "prompt_template", "pi": "prompt_template", "hermes": "prompt_template"},
        "insert": "/browser ",
        "i18n": {
            "en": {"usage": "/browser <task or url>", "description": "Web inspection / browser workflow task.", "badges": ["AGY native", "All"]},
            "zh-TW": {"usage": "/browser <任務或網址>", "description": "網頁檢視與瀏覽器自動化工作流程。", "badges": ["AGY 原生", "全部"]},
            "de": {"usage": "/browser <Aufgabe oder URL>", "description": "Web-Inspektion und Browser-Workflow.", "badges": ["AGY nativ", "Alle"]},
        },
    },
    {
        "name": "review",
        "family": "control",
        "origin": "builtin",
        "execution_kind": "native",
        "is_control": False,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "native", "antigravity": "prompt_template", "claude": "prompt_template", "opencode": "prompt_template", "pi": "prompt_template", "hermes": "prompt_template"},
        "insert": "/review ",
        "i18n": {
            "en": {"usage": "/review [uncommitted|branch <ref>|commit <sha>|ultrareview|focus]", "description": "Independent code and diff review (Codex native review/start + structured review workflow).", "badges": ["Codex native", "All"]},
            "zh-TW": {"usage": "/review [uncommitted|branch <ref>|commit <sha>|ultrareview|焦點]", "description": "獨立程式碼與差異審查（Codex 原生 review/start + 所有供應商）。", "badges": ["Codex 原生", "全部"]},
            "de": {"usage": "/review [uncommitted|branch <Ref>|commit <SHA>|ultrareview|Fokus]", "description": "Unabhängiges Code- und Diff-Review (Codex nativ review/start + alle Provider).", "badges": ["Codex nativ", "Alle"]},
        },
    },
    {
        "name": "discuss",
        "family": "control",
        "origin": "builtin",
        "execution_kind": "concile",
        "is_control": True,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "concile", "antigravity": "concile", "claude": "concile", "opencode": "concile", "pi": "concile", "hermes": "concile"},
        "insert": "/discuss ",
        "i18n": {
            "en": {"usage": "/discuss [prompt]", "description": "Discussion round: all active participants respond directly to each other's replies.", "badges": ["Concile"]},
            "zh-TW": {"usage": "/discuss [引導]", "description": "互相討論回合：所有啟用中的成員直接針對彼此的回覆進行回應。", "badges": ["Concile"]},
            "de": {"usage": "/discuss [Impuls]", "description": "Diskussionsrunde: Alle aktiven Teilnehmer reagieren direkt aufeinander.", "badges": ["Concile"]},
        },
    },
    {
        "name": "stop",
        "family": "control",
        "origin": "builtin",
        "execution_kind": "concile",
        "is_control": True,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "concile", "antigravity": "concile", "claude": "concile", "opencode": "concile", "pi": "concile", "hermes": "concile"},
        "insert": "/stop",
        "i18n": {
            "en": {"usage": "/stop [@seat]", "description": "Immediately stop a targeted seat or all running and queued agents in this room.", "badges": ["Concile"]},
            "zh-TW": {"usage": "/stop [@seat]", "description": "立即停止指定成員或此房間內所有執行中與排隊中的代理。", "badges": ["Concile"]},
            "de": {"usage": "/stop [@seat]", "description": "Stoppt sofort einen gezielten Seat oder alle laufenden und eingereihten Agenten.", "badges": ["Concile"]},
        },
    },
    # --- Planning & Reasoning ---
    {
        "name": "plan",
        "family": "inspection",
        "origin": "builtin",
        "execution_kind": "native",
        "is_control": False,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"antigravity": "native", "claude": "native", "codex": "prompt_template", "opencode": "prompt_template", "pi": "prompt_template", "hermes": "prompt_template"},
        "insert": "/plan ",
        "i18n": {
            "en": {"usage": "/plan [on|off|<task>]", "description": "Switch supported seats to plan mode or draft a verifiable implementation plan.", "badges": ["AGY native", "Claude native", "All"]},
            "zh-TW": {"usage": "/plan [on|off|<任務>]", "description": "切換支援的成員至規劃模式，或產出可驗證的實作計畫。", "badges": ["AGY 原生", "Claude 原生", "全部"]},
            "de": {"usage": "/plan [on|off|<Aufgabe>]", "description": "Schaltet unterstützte Seats in den Plan-Modus oder erstellt einen prüfbaren Plan.", "badges": ["AGY nativ", "Claude nativ", "Alle"]},
        },
    },
    {
        "name": "grill-me",
        "family": "inspection",
        "origin": "builtin",
        "execution_kind": "native",
        "is_control": False,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"antigravity": "native", "codex": "native", "claude": "prompt_template", "opencode": "prompt_template", "pi": "prompt_template", "hermes": "prompt_template"},
        "insert": "/grill-me ",
        "i18n": {
            "en": {"usage": "/grill-me [topic]", "description": "Resolve design decisions via structured interview (`requestUserInput` where supported).", "badges": ["AGY native", "All"]},
            "zh-TW": {"usage": "/grill-me [主題]", "description": "透過結構化訪談釐清設計決策（支援時使用 requestUserInput）。", "badges": ["AGY 原生", "全部"]},
            "de": {"usage": "/grill-me [Thema]", "description": "Design-Entscheidungen im strukturierten Interview klären (`requestUserInput` wo unterstützt).", "badges": ["AGY nativ", "Alle"]},
        },
    },
    {
        "name": "boost",
        "family": "inspection",
        "origin": "builtin",
        "execution_kind": "native",
        "is_control": False,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"antigravity": "native", "codex": "prompt_template", "claude": "prompt_template", "opencode": "prompt_template", "pi": "prompt_template", "hermes": "prompt_template"},
        "insert": "/boost ",
        "i18n": {
            "en": {"usage": "/boost <task>", "description": "Deep multi-perspective reasoning, strategy, and rigorous verification.", "badges": ["AGY native", "All"]},
            "zh-TW": {"usage": "/boost <任務>", "description": "深度多角度推理、策略規劃與嚴格驗證。", "badges": ["AGY 原生", "全部"]},
            "de": {"usage": "/boost <Aufgabe>", "description": "Tiefes Multi-Perspektiven-Reasoning, Strategie und strenge Verifikation.", "badges": ["AGY nativ", "Alle"]},
        },
    },
    # --- Inspection & Runtime Controls ---
    {
        "name": "diff",
        "family": "inspection",
        "origin": "builtin",
        "execution_kind": "concile",
        "is_control": True,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "concile", "antigravity": "concile", "claude": "concile", "opencode": "concile", "pi": "concile", "hermes": "concile"},
        "insert": "/diff",
        "i18n": {
            "en": {"usage": "/diff", "description": "Inspect current Git/workspace diff summary without starting a model turn.", "badges": ["Concile"]},
            "zh-TW": {"usage": "/diff", "description": "檢視目前 Git／工作區差異摘要（不觸發模型回合）。", "badges": ["Concile"]},
            "de": {"usage": "/diff", "description": "Zeigt die aktuelle Git-/Workspace-Diff-Übersicht ohne Modell-Turn.", "badges": ["Concile"]},
        },
    },
    {
        "name": "context",
        "family": "inspection",
        "origin": "builtin",
        "execution_kind": "concile",
        "is_control": True,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "concile", "antigravity": "concile", "claude": "concile", "opencode": "concile", "pi": "concile", "hermes": "concile"},
        "insert": "/context",
        "i18n": {
            "en": {"usage": "/context", "description": "Inspect room context projection cursors, active sessions, and attachments.", "badges": ["Concile"]},
            "zh-TW": {"usage": "/context", "description": "檢視房間上下文投射進度、工作階段與附件摘要。", "badges": ["Concile"]},
            "de": {"usage": "/context", "description": "Zeigt Kontext-Cursor, aktive Sessions und Anhänge des Raums.", "badges": ["Concile"]},
        },
    },
    {
        "name": "usage",
        "family": "inspection",
        "origin": "builtin",
        "execution_kind": "concile",
        "is_control": True,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "concile", "antigravity": "concile", "claude": "concile", "opencode": "concile", "pi": "concile", "hermes": "concile"},
        "insert": "/usage",
        "i18n": {
            "en": {"usage": "/usage", "description": "Show token usage, cost, and rate-limit telemetry per seat and goal.", "badges": ["Concile"]},
            "zh-TW": {"usage": "/usage", "description": "顯示各成員與目標的 Token 用量、費用與速率限制遙測。", "badges": ["Concile"]},
            "de": {"usage": "/usage", "description": "Zeigt Token-Verbrauch, Kosten und Rate-Limit-Telemetrie je Seat und Goal.", "badges": ["Concile"]},
        },
    },
    {
        "name": "tasks",
        "family": "inspection",
        "origin": "builtin",
        "execution_kind": "concile",
        "is_control": True,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "concile", "antigravity": "concile", "claude": "concile", "opencode": "concile", "pi": "concile", "hermes": "concile"},
        "insert": "/tasks",
        "i18n": {
            "en": {"usage": "/tasks", "description": "List running runs, open goals, pending interactions, workflows, and schedules.", "badges": ["Concile"]},
            "zh-TW": {"usage": "/tasks", "description": "列出執行中的回合、進行中目標、待處理互動、工作流程與排程。", "badges": ["Concile"]},
            "de": {"usage": "/tasks", "description": "Listet aktive Läufe, offene Goals, Interaktionen, Workflows und Schedules.", "badges": ["Concile"]},
        },
    },
    {
        "name": "add-dir",
        "family": "inspection",
        "origin": "builtin",
        "execution_kind": "concile",
        "is_control": True,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "concile", "antigravity": "concile", "claude": "concile", "opencode": "concile", "pi": "concile", "hermes": "concile"},
        "insert": "/add-dir ",
        "i18n": {
            "en": {"usage": "/add-dir <path>", "description": "Register an additional workspace directory for supported seats and attachments.", "badges": ["Concile"]},
            "zh-TW": {"usage": "/add-dir <路徑>", "description": "為支援的成員與附件登錄額外的工作區目錄。", "badges": ["Concile"]},
            "de": {"usage": "/add-dir <Pfad>", "description": "Registriert ein zusätzliches Arbeitsverzeichnis für unterstützte Seats und Anhänge.", "badges": ["Concile"]},
        },
    },
    {
        "name": "worktree",
        "family": "inspection",
        "origin": "builtin",
        "execution_kind": "concile",
        "is_control": True,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "concile", "antigravity": "concile", "claude": "concile", "opencode": "concile", "pi": "concile", "hermes": "concile"},
        "insert": "/worktree ",
        "i18n": {
            "en": {"usage": "/worktree enable | disable | status | create [@seat] | diff [@seat] | apply @seat | prune", "description": "Manage isolated Git worktrees per writer seat with verified patch application.", "badges": ["Concile"]},
            "zh-TW": {"usage": "/worktree enable | disable | status | create [@seat] | diff [@seat] | apply @seat | prune", "description": "為各寫入成員管理隔離的 Git worktree 與驗證後修補套用。", "badges": ["Concile"]},
            "de": {"usage": "/worktree enable | disable | status | create [@seat] | diff [@seat] | apply @seat | prune", "description": "Verwaltet isolierte Git-Worktrees pro schreibendem Seat inkl. geprüfter Patch-Übernahme.", "badges": ["Concile"]},
        },
    },
    {
        "name": "model",
        "family": "inspection",
        "origin": "builtin",
        "execution_kind": "concile",
        "is_control": True,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "concile", "antigravity": "concile", "claude": "concile", "opencode": "concile", "pi": "concile", "hermes": "concile"},
        "insert": "/model ",
        "i18n": {
            "en": {"usage": "/model [model_id]", "description": "Show or switch a seat's active model.", "badges": ["Concile"]},
            "zh-TW": {"usage": "/model [模型 ID]", "description": "檢視或切換成員使用的模型。", "badges": ["Concile"]},
            "de": {"usage": "/model [Modell-ID]", "description": "Zeigt oder wechselt das aktive Modell eines Seats.", "badges": ["Concile"]},
        },
    },
    {
        "name": "effort",
        "family": "inspection",
        "origin": "builtin",
        "execution_kind": "concile",
        "is_control": True,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "concile", "antigravity": "concile", "claude": "concile", "opencode": "concile", "pi": "concile", "hermes": "concile"},
        "insert": "/effort ",
        "i18n": {
            "en": {"usage": "/effort <off|low|medium|high|xhigh|max|ultra>", "description": "Adjust a seat's reasoning effort level.", "badges": ["Concile"]},
            "zh-TW": {"usage": "/effort <off|low|medium|high|xhigh|max|ultra>", "description": "調整成員的思考推理強度。", "badges": ["Concile"]},
            "de": {"usage": "/effort <off|low|medium|high|xhigh|max|ultra>", "description": "Ändert die Reasoning-Tiefe eines Seats.", "badges": ["Concile"]},
        },
    },
    {
        "name": "mode",
        "family": "inspection",
        "origin": "builtin",
        "execution_kind": "concile",
        "is_control": True,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "concile", "antigravity": "concile", "claude": "concile", "opencode": "concile", "pi": "concile", "hermes": "concile"},
        "insert": "/mode ",
        "i18n": {
            "en": {"usage": "/mode <read-only|workspace-edit|full-access|turbo>", "description": "Update seat access mode and inspect effective enforceable policy.", "badges": ["Concile"]},
            "zh-TW": {"usage": "/mode <read-only|workspace-edit|full-access|turbo>", "description": "切換存取權限模式並檢視實際可執行的安全策略。", "badges": ["Concile"]},
            "de": {"usage": "/mode <read-only|workspace-edit|full-access|turbo>", "description": "Ändert den Zugriffsmodus und zeigt die effektiv durchsetzbare Policy.", "badges": ["Concile"]},
        },
    },
    # --- Group workflows (P2-E2) ---
    {
        "name": "teamwork",
        "family": "workflow",
        "origin": "builtin",
        "execution_kind": "concile",
        "is_control": False,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"antigravity": "native", "codex": "concile", "claude": "concile", "opencode": "concile", "pi": "concile", "hermes": "concile"},
        "insert": "/teamwork ",
        "i18n": {
            "en": {"usage": "/teamwork <task>", "description": "Resumable multi-agent workflow with structured evidence and independent verifier.", "badges": ["Concile", "AGY native"]},
            "zh-TW": {"usage": "/teamwork <任務>", "description": "可續接的多代理工作流程，具結構化證據與獨立驗證者。", "badges": ["Concile", "AGY 原生"]},
            "de": {"usage": "/teamwork <Aufgabe>", "description": "Wiederaufnehmbarer Multi-Agenten-Workflow mit Belegen und unabhängigem Verifier.", "badges": ["Concile", "AGY nativ"]},
        },
    },
    {
        "name": "swarm",
        "family": "workflow",
        "origin": "builtin",
        "execution_kind": "concile",
        "is_control": False,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"antigravity": "native", "codex": "concile", "claude": "concile", "opencode": "concile", "pi": "concile", "hermes": "concile"},
        "insert": "/swarm ",
        "i18n": {
            "en": {"usage": "/swarm <task>", "description": "Parallel agent swarm with named workstreams and independent verifier.", "badges": ["Concile", "AGY native"]},
            "zh-TW": {"usage": "/swarm <任務>", "description": "平行代理蜂群模式，具名分工並交叉驗證。", "badges": ["Concile", "AGY 原生"]},
            "de": {"usage": "/swarm <Aufgabe>", "description": "Paralleler Agenten-Swarm mit benannten Workern und Verifier.", "badges": ["Concile", "AGY nativ"]},
        },
    },
    {
        "name": "research",
        "family": "workflow",
        "origin": "builtin",
        "execution_kind": "concile",
        "is_control": False,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "concile", "antigravity": "concile", "claude": "concile", "opencode": "concile", "pi": "concile", "hermes": "concile"},
        "insert": "/research ",
        "i18n": {
            "en": {"usage": "/research <topic>", "description": "Evidence-backed structured research workflow with counter-findings.", "badges": ["Concile"]},
            "zh-TW": {"usage": "/research <主題>", "description": "具實證依據與反例檢驗的結構化研究流程。", "badges": ["Concile"]},
            "de": {"usage": "/research <Thema>", "description": "Evidenzgestützter Forschungs-Workflow mit Gegenbefunden.", "badges": ["Concile"]},
        },
    },
    {
        "name": "brainstorm",
        "family": "workflow",
        "origin": "builtin",
        "execution_kind": "concile",
        "is_control": False,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "concile", "antigravity": "concile", "claude": "concile", "opencode": "concile", "pi": "concile", "hermes": "concile"},
        "insert": "/brainstorm ",
        "i18n": {
            "en": {"usage": "/brainstorm <topic>", "description": "Structured multi-perspective ideation workflow with trade-off synthesis.", "badges": ["Concile"]},
            "zh-TW": {"usage": "/brainstorm <主題>", "description": "結構化多角度腦力激盪與權衡綜合流程。", "badges": ["Concile"]},
            "de": {"usage": "/brainstorm <Thema>", "description": "Strukturierte Multi-Perspektiven-Ideenentwicklung mit Abwägung.", "badges": ["Concile"]},
        },
    },
    {
        "name": "learn",
        "family": "workflow",
        "origin": "builtin",
        "execution_kind": "native",
        "is_control": False,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"antigravity": "native", "codex": "concile", "claude": "concile", "opencode": "concile", "pi": "concile", "hermes": "concile"},
        "insert": "/learn ",
        "i18n": {
            "en": {"usage": "/learn [insight]", "description": "Persist corrections or proven patterns permanently as a skill or rule.", "badges": ["AGY native", "Concile"]},
            "zh-TW": {"usage": "/learn [心得]", "description": "將修正經驗或最佳實務永久整理成 Skill 或規則。", "badges": ["AGY 原生", "Concile"]},
            "de": {"usage": "/learn [Erkenntnis]", "description": "Korrekturen oder bewährte Muster dauerhaft als Skill oder Regel festhalten.", "badges": ["AGY nativ", "Concile"]},
        },
    },
    {
        "name": "alien-science",
        "family": "workflow",
        "origin": "builtin",
        "execution_kind": "concile",
        "is_control": False,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "concile", "antigravity": "concile", "claude": "concile", "opencode": "concile", "pi": "concile", "hermes": "concile"},
        "insert": "/alien-science ",
        "i18n": {
            "en": {"usage": "/alien-science <problem>", "description": "Qualitative Alien-Science recombination with falsifiable hypotheses and verifier.", "badges": ["Concile"]},
            "zh-TW": {"usage": "/alien-science <問題>", "description": "質性 Alien-Science 概念重組與可證偽假設驗證流程。", "badges": ["Concile"]},
            "de": {"usage": "/alien-science <Problem>", "description": "Qualitative Alien-Science-Synthese mit falsifizierbaren Hypothesen und Verifier.", "badges": ["Concile"]},
        },
    },
    # --- Discovery ---
    {
        "name": "skills",
        "family": "discovery",
        "origin": "builtin",
        "execution_kind": "concile",
        "is_control": True,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "concile", "antigravity": "concile", "claude": "concile", "opencode": "concile", "pi": "concile", "hermes": "concile"},
        "insert": "/skills",
        "i18n": {
            "en": {"usage": "/skills", "description": "List discovered workspace, Codex, and Hermes skills.", "badges": ["Concile"]},
            "zh-TW": {"usage": "/skills", "description": "列出偵測到的工作區、Codex 與 Hermes Skills。", "badges": ["Concile"]},
            "de": {"usage": "/skills", "description": "Listet erkannte Workspace-, Codex- und Hermes-Skills auf.", "badges": ["Concile"]},
        },
    },
    {
        "name": "agents",
        "family": "discovery",
        "origin": "builtin",
        "execution_kind": "concile",
        "is_control": True,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "concile", "antigravity": "native", "claude": "concile", "opencode": "concile", "pi": "concile", "hermes": "concile"},
        "insert": "/agents",
        "i18n": {
            "en": {"usage": "/agents", "description": "List configured seats, subagents, and `agy agents` discovery.", "badges": ["Concile", "AGY native"]},
            "zh-TW": {"usage": "/agents", "description": "列出房間成員、子代理與 `agy agents` 探索結果。", "badges": ["Concile", "AGY 原生"]},
            "de": {"usage": "/agents", "description": "Listet konfigurierte Seats, Subagenten und `agy agents` auf.", "badges": ["Concile", "AGY nativ"]},
        },
    },
    {
        "name": "mcp",
        "family": "discovery",
        "origin": "builtin",
        "execution_kind": "concile",
        "is_control": True,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "concile", "antigravity": "concile", "claude": "concile", "opencode": "concile", "pi": "concile", "hermes": "concile"},
        "insert": "/mcp",
        "i18n": {
            "en": {"usage": "/mcp", "description": "Inspect MCP server exposure and read-only MCP enforcement per seat.", "badges": ["Concile"]},
            "zh-TW": {"usage": "/mcp", "description": "檢視各成員的 MCP 伺服器狀態與唯讀封鎖策略。", "badges": ["Concile"]},
            "de": {"usage": "/mcp", "description": "Zeigt MCP-Server-Status und Read-Only-MCP-Durchsetzung pro Seat.", "badges": ["Concile"]},
        },
    },
    {
        "name": "hooks",
        "family": "discovery",
        "origin": "builtin",
        "execution_kind": "concile",
        "is_control": True,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "concile", "antigravity": "concile", "claude": "concile", "opencode": "concile", "pi": "concile", "hermes": "concile"},
        "insert": "/hooks",
        "i18n": {
            "en": {"usage": "/hooks", "description": "Inspect active hooks and safety guards for the current workspace.", "badges": ["Concile"]},
            "zh-TW": {"usage": "/hooks", "description": "檢視目前工作區啟用的 Hooks 與安全防護。", "badges": ["Concile"]},
            "de": {"usage": "/hooks", "description": "Zeigt aktive Hooks und Sicherheitsregeln im aktuellen Workspace.", "badges": ["Concile"]},
        },
    },
    # --- Native UI Only (Spec v2 §1.2: NEVER executed headless!) ---
    {
        "name": "login",
        "family": "native_ui",
        "origin": "builtin",
        "execution_kind": "native_ui_only",
        "is_control": True,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "native_ui_only", "antigravity": "native_ui_only", "claude": "native_ui_only", "opencode": "native_ui_only", "pi": "native_ui_only", "hermes": "native_ui_only"},
        "insert": "/login",
        "native_ui_hint": "Run provider login interactively in your native terminal/host (`codex login`, `claude auth login`, `agy acp --login`, `opencode acp --login`, `pi auth login`).",
        "i18n": {
            "en": {"usage": "/login", "description": "Interactive provider sign-in — open in native CLI/Desktop UI (not run headless).", "badges": ["Native UI Only"]},
            "zh-TW": {"usage": "/login", "description": "互動式供應商登入 — 請於原生終端機／桌面介面執行（不於無頭模式執行）。", "badges": ["僅限原生介面"]},
            "de": {"usage": "/login", "description": "Interaktive Provider-Anmeldung — in der nativen CLI/Desktop-UI öffnen (nicht headless).", "badges": ["Nur native UI"]},
        },
    },
    {
        "name": "logout",
        "family": "native_ui",
        "origin": "builtin",
        "execution_kind": "native_ui_only",
        "is_control": True,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "native_ui_only", "antigravity": "native_ui_only", "claude": "native_ui_only", "opencode": "native_ui_only", "pi": "native_ui_only", "hermes": "native_ui_only"},
        "insert": "/logout",
        "native_ui_hint": "Sign out via your native host CLI/Desktop UI (`codex logout`, `claude auth logout`, `pi auth logout`).",
        "i18n": {
            "en": {"usage": "/logout", "description": "Interactive provider sign-out — open in native CLI/Desktop UI.", "badges": ["Native UI Only"]},
            "zh-TW": {"usage": "/logout", "description": "互動式供應商登出 — 請於原生終端機／桌面介面執行。", "badges": ["僅限原生介面"]},
            "de": {"usage": "/logout", "description": "Interaktive Provider-Abmeldung — in der nativen CLI/Desktop-UI öffnen.", "badges": ["Nur native UI"]},
        },
    },
    {
        "name": "keybindings",
        "family": "native_ui",
        "origin": "builtin",
        "execution_kind": "native_ui_only",
        "is_control": True,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "native_ui_only", "antigravity": "native_ui_only", "claude": "native_ui_only", "opencode": "native_ui_only", "pi": "native_ui_only", "hermes": "native_ui_only"},
        "insert": "/keybindings",
        "native_ui_hint": "Configure keybindings directly inside Antigravity Desktop, Codex Desktop, Claude Desktop, or terminal TUI.",
        "i18n": {
            "en": {"usage": "/keybindings", "description": "Host keyboard shortcut settings — native Desktop/TUI menu only.", "badges": ["Native UI Only"]},
            "zh-TW": {"usage": "/keybindings", "description": "主機快速鍵設定 — 僅限原生桌面／TUI 選單。", "badges": ["僅限原生介面"]},
            "de": {"usage": "/keybindings", "description": "Tastenkürzel-Einstellungen — nur im nativen Desktop-/TUI-Menü.", "badges": ["Nur native UI"]},
        },
    },
    {
        "name": "config",
        "family": "native_ui",
        "origin": "builtin",
        "execution_kind": "native_ui_only",
        "is_control": True,
        "requires_single_seat": False,
        "required_access": "any",
        "provider_modes": {"codex": "native_ui_only", "antigravity": "native_ui_only", "claude": "native_ui_only", "opencode": "native_ui_only", "pi": "native_ui_only", "hermes": "native_ui_only"},
        "insert": "/config",
        "native_ui_hint": "Open provider config directly in native CLI/Desktop (`pi config`, `~/.codex/config.toml`, `~/.claude/settings.json`).",
        "i18n": {
            "en": {"usage": "/config", "description": "Provider configuration menu — native Desktop/TUI only.", "badges": ["Native UI Only"]},
            "zh-TW": {"usage": "/config", "description": "供應商設定選單 — 僅限原生桌面／TUI。", "badges": ["僅限原生介面"]},
            "de": {"usage": "/config", "description": "Provider-Konfigurationsmenü — nur in der nativen Desktop-/TUI-Oberfläche.", "badges": ["Nur native UI"]},
        },
    },
]

# Action entries are distinct from model turns and can be used even when
# the seat currently has a blocked execution mode (e.g. leaving plan mode).
for _command, _usage, _modes, _texts in (
    ("plan on", "/plan on", {p: "concile" for p in ("codex", "claude", "opencode", "pi", "antigravity", "hermes")},
     ("Restrict this seat to read-only.", "將此成員限制為唯讀。", "Diesen Seat auf Lesezugriff beschränken.")),
    ("plan off", "/plan off", {p: "concile" for p in ("codex", "claude", "opencode", "pi", "antigravity", "hermes")},
     ("Restore configured access.", "恢復已設定的存取權限。", "Konfigurierte Rechte wieder anwenden.")),
    ("goal pause", "/goal pause", {"codex": "native", "claude": "concile"},
     ("Pause the goal.", "暫停目標。", "Ziel pausieren.")),
    ("goal resume", "/goal resume", {"codex": "native", "claude": "native"},
     ("Resume the goal.", "繼續目標。", "Ziel fortsetzen.")),
    ("goal budget", "/goal budget", {"codex": "native", "claude": "concile", "antigravity": "concile"},
     ("Set the goal budget.", "設定目標預算。", "Zielbudget setzen.")),
):
    _COMMAND_SPECS.append({
        "name": _command, "family": _command.split()[0], "origin": "builtin",
        "execution_kind": "concile", "provider_modes": _modes, "is_control": True,
        "requires_single_seat": False, "insert": _usage + (" " if _command.endswith("budget") else ""),
        "i18n": {lang: {"usage": _usage, "description": text, "badges": ["Concile"]}
                 for lang, text in zip(("en", "zh-TW", "de"), _texts)},
    })

COMMAND_SPECS_BY_NAME: Dict[str, Dict[str, Any]] = {spec["name"]: spec for spec in _COMMAND_SPECS}


def _parse_skill_frontmatter(skill_md: Path) -> Tuple[str, str]:
    """Extract `(name, description)` from a SKILL.md YAML frontmatter using pure stdlib."""
    name = skill_md.parent.name
    desc = ""
    try:
        st = os.lstat(skill_md)
        if stat.S_ISLNK(st.st_mode) or st.st_size > 256_000:
            return name, desc
        text = skill_md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return name, desc
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            fm = parts[1]
            for raw in fm.splitlines():
                line = raw.strip()
                if line.lower().startswith("name:"):
                    cand = line.split(":", 1)[1].strip().strip("'\"")
                    if cand:
                        name = cand
                elif line.lower().startswith("description:"):
                    cand = line.split(":", 1)[1].strip().strip("'\"")
                    if cand:
                        desc = cand[:220]
    return name, desc


def read_workspace_skill(entry: Dict[str, Any], workspace_path: str) -> str:
    """Open only the catalogued SKILL.md under its declared skill root."""
    roots = {"workspace_agents_skill": (".agents", "skills"), "workspace_codex_skill": (".codex", "skills"),
             "workspace_claude_skill": (".claude", "skills"), "hermes_skill": ("skills",)}
    origin = entry.get("origin")
    if origin not in roots:
        raise ValueError("Unknown workspace skill source.")
    base = (Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes") if origin == "hermes_skill"
            else Path(workspace_path)).expanduser().resolve()
    path = Path(entry["path"])
    parts = path.relative_to(base).parts
    if (parts[:len(roots[origin])] != roots[origin] or parts[-1] != "SKILL.md"
            or ".." in parts or len(parts) not in (len(roots[origin]) + 1, len(roots[origin]) + 2)):
        raise ValueError("Invalid workspace skill path.")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(base, flags)
    try:
        for part in parts[:-1]:
            new_fd = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = new_fd
        with os.fdopen(os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Skill must be a regular file.")
            data = stream.read(256_001)
            if len(data) > 256_000:
                raise ValueError("Skill exceeds the size limit.")
            return data.decode("utf-8")
    finally:
        os.close(fd)


def discover_workspace_skills(
    workspace_path: str = "",
    *,
    include_home_hermes: bool = True,
    extra_roots: Optional[Sequence[Tuple[str, Path]]] = None,
) -> List[Dict[str, Any]]:
    """Discover local skills from `.agents/skills`, `.claude/skills`, `.codex/skills`, and `~/.hermes/skills`."""
    roots: List[Tuple[str, Path]] = []
    if workspace_path:
        ws = Path(workspace_path).expanduser()
        if ws.is_dir():
            for rel, origin in (
                (".agents/skills", "workspace_agents_skill"),
                (".claude/skills", "workspace_claude_skill"),
                (".codex/skills", "workspace_codex_skill"),
            ):
                roots.append((origin, ws / rel))
    if include_home_hermes:
        hermes_home = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes")).expanduser()
        roots.append(("hermes_skill", hermes_home / "skills"))
    if extra_roots:
        roots.extend(extra_roots)

    found: List[Dict[str, Any]] = []
    seen_paths: set[str] = set()
    for origin, root_dir in roots:
        try:
            if not root_dir.is_dir() or root_dir.is_symlink():
                continue
            resolved_root = root_dir.resolve()
            for entry in sorted(root_dir.iterdir()):
                if entry.name.startswith(".") or entry.is_symlink():
                    continue
                skill_md = entry / "SKILL.md" if entry.is_dir() else (entry if entry.name == "SKILL.md" else None)
                if skill_md is None or not skill_md.is_file() or skill_md.is_symlink():
                    continue
                rp = str(skill_md.resolve())
                if resolved_root not in Path(rp).parents or rp in seen_paths:
                    continue
                seen_paths.add(rp)
                sname, sdesc = _parse_skill_frontmatter(skill_md)
                clean_cmd = re.sub(r"[^a-z0-9_-]+", "-", sname.strip().lower()).strip("-")[:48]
                if not clean_cmd:
                    continue
                found.append(
                    {
                        "name": clean_cmd,
                        "display_name": sname,
                        "description": sdesc or f"Workspace skill `{sname}`",
                        "origin": origin,
                        "path": rp,
                        "execution_kind": "prompt_template",
                    }
                )
                if len(found) >= 80:
                    return found
        except OSError:
            logger.debug("could not scan a workspace skills directory; skipping it", exc_info=True)
            continue
    return found


def _spec_to_localized_entry(spec: Dict[str, Any], locale: str, *, worktrees_enabled: bool = True) -> Dict[str, Any]:
    loc_table = spec["i18n"].get(locale) or spec["i18n"][DEFAULT_LOCALE]
    exec_kind = str(spec["execution_kind"])
    available = True
    unavailable_reason = ""
    if spec["name"] == "worktree" and not worktrees_enabled:
        available = False
        unavailable_reason = "Worktree isolation is currently disabled."
    modes = dict(spec.get("provider_modes") or {})
    # Shared Concile commands/templates have the same path on all ACP transports.
    if modes.get("opencode") in ("concile", "prompt_template", "native_ui_only"):
        modes.update({k: modes["opencode"] for k in ("acp", "hermes_acp")})
    return {
        "name": spec["name"],
        "family": spec["family"],
        "origin": spec["origin"],
        "execution_kind": exec_kind,
        "execution_kind_label": _EXEC_KIND_BADGE_LABELS.get(locale, _EXEC_KIND_BADGE_LABELS["en"]).get(exec_kind, exec_kind),
        "is_control": bool(spec.get("is_control")),
        "requires_single_seat": bool(spec.get("requires_single_seat")),
        "required_access": str(spec.get("required_access") or "any"),
        "provider_modes": modes,
        "min_versions": dict(_PROVIDER_MIN_VERSIONS),
        "usage": loc_table["usage"],
        "description": loc_table["description"],
        "badges": list(loc_table["badges"]),
        "insert": spec["insert"],
        "available": available,
        **({"unavailable_reason": unavailable_reason} if unavailable_reason else {}),
        **({"native_ui_hint": spec["native_ui_hint"]} if spec.get("native_ui_hint") else {}),
    }


def get_slash_commands(locale: Optional[str] = None, *, worktrees_enabled: bool = True) -> List[Dict[str, Any]]:
    loc = normalize_locale(locale) or DEFAULT_LOCALE
    return [_spec_to_localized_entry(spec, loc, worktrees_enabled=worktrees_enabled) for spec in _COMMAND_SPECS]


def build_capability_catalog(
    *,
    locale: Optional[str] = None,
    seat_configs: Optional[Sequence[Dict[str, Any]]] = None,
    effective_policies: Optional[Dict[str, Dict[str, Any]]] = None,
    workspace_path: str = "",
    dynamic_commands: Optional[Sequence[Dict[str, Any]]] = None,
    codex_skills: Optional[Sequence[Dict[str, Any]]] = None,
    agy_agents: Optional[Sequence[Dict[str, Any]]] = None,
    include_home_hermes: bool = True,
    worktrees_enabled: bool = True,
) -> List[Dict[str, Any]]:
    """Build the merged, collision-safe, seat-aware declarative command palette (P1-C2)."""
    loc = normalize_locale(locale) or DEFAULT_LOCALE
    entries = get_slash_commands(loc, worktrees_enabled=worktrees_enabled)
    by_name: Dict[str, Dict[str, Any]] = {e["name"]: e for e in entries}

    # Merge dynamic discoveries (workspace skills, Codex skills/list, AGY agents, ACP available_commands_update)
    dynamic_sources: List[Dict[str, Any]] = []
    if workspace_path:
        dynamic_sources.extend(discover_workspace_skills(workspace_path, include_home_hermes=include_home_hermes))
    for sk in (codex_skills or []):
        if isinstance(sk, dict) and sk.get("name"):
            dynamic_sources.append(
                {
                    "name": str(sk["name"]).strip().lower().lstrip("/"),
                    "description": str(sk.get("description") or "Codex skill"),
                    "origin": "codex_skill",
                    "execution_kind": "native" if sk.get("path") else "prompt_template",
                    "path": str(sk.get("path") or ""),
                    "provider": "codex",
                }
            )
    for ag in (agy_agents or []):
        if isinstance(ag, dict) and ag.get("name"):
            dynamic_sources.append(
                {
                    "name": f"agent:{str(ag['name']).strip().lower()}",
                    "description": str(ag.get("description") or "Antigravity agent"),
                    "origin": "agy_agent",
                    "execution_kind": "native",
                    "provider": "antigravity",
                    "agent": str(ag["name"]),
                }
            )
    for dc in (dynamic_commands or []):
        if isinstance(dc, dict) and dc.get("name"):
            dynamic_sources.append(
                {
                    "name": str(dc["name"]).strip().lower().lstrip("/"),
                    "description": str(dc.get("description") or "ACP dynamic command"),
                    "origin": str(dc.get("origin") or "acp_dynamic"),
                    "execution_kind": str(dc.get("execution_kind") or "native"),
                    "provider": str(dc.get("provider") or "acp"),
                    "seat_sessions": dict(dc.get("seat_sessions") or {}),
                    "wire_name": str(dc["name"]).strip().lstrip("/"),
                }
            )

    kind_labels = _EXEC_KIND_BADGE_LABELS.get(loc, _EXEC_KIND_BADGE_LABELS["en"])
    for dyn in dynamic_sources:
        raw_name = re.sub(r"[^a-z0-9_:-]+", "-", str(dyn.get("name") or "").strip().lower()).strip("-")
        if not raw_name:
            continue
        origin = str(dyn.get("origin") or "dynamic")
        exec_kind = str(dyn.get("execution_kind") or "prompt_template")
        if exec_kind not in VALID_EXECUTION_KINDS:
            exec_kind = "prompt_template"
        collision = False
        shadowed = ""
        final_name = raw_name
        if raw_name in by_name:
            # Built-in commands (especially control commands!) are NEVER shadowed — disambiguate cleanly!
            collision = True
            shadowed = raw_name
            prefix = origin.split("_", 1)[0]
            final_name = f"{prefix}:{raw_name}"
            idx = 2
            while final_name in by_name:
                final_name = f"{prefix}:{raw_name}-{idx}"
                idx += 1
        prov_hint = str(dyn.get("provider") or "")
        p_modes = (
            {prov_hint: exec_kind}
            if prov_hint
            else {
                "antigravity": exec_kind,
                "codex": exec_kind,
                "claude": exec_kind,
                "opencode": exec_kind,
                "pi": exec_kind,
                "hermes": exec_kind,
                "acp": exec_kind,
                "hermes_acp": exec_kind,
            }
        )
        entry: Dict[str, Any] = {
            "name": final_name,
            "wire_name": dyn.get("wire_name") or raw_name,
            **({"seat_sessions": dyn["seat_sessions"]} if dyn.get("seat_sessions") else {}),
            **({"agent": dyn["agent"]} if dyn.get("agent") else {}),
            "family": "skill",
            "origin": origin,
            "execution_kind": exec_kind,
            "execution_kind_label": kind_labels.get(exec_kind, exec_kind),
            "is_control": False,
            "requires_single_seat": False,
            "required_access": "any",
            "provider_modes": p_modes,
            "min_versions": dict(_PROVIDER_MIN_VERSIONS),
            "usage": f"/{final_name} [args]",
            "description": str(dyn.get("description") or ""),
            "badges": [origin, kind_labels.get(exec_kind, exec_kind)],
            "insert": f"/{final_name} ",
            "available": True,
            "collision": collision,
            **({"shadowed_builtin": shadowed} if shadowed else {}),
            **({"path": dyn["path"]} if dyn.get("path") else {}),
        }
        entries.append(entry)
        by_name[final_name] = entry

    # Annotate per-seat capability matrix when seat_configs are supplied
    if seat_configs:
        for entry in entries:
            p_modes = entry.get("provider_modes") or {}
            seat_caps: Dict[str, Dict[str, Any]] = {}
            any_ok = False
            for cfg in seat_configs:
                h = str(cfg.get("handle") or "")
                prov = str(cfg.get("provider") or "")
                mode = p_modes.get(prov)
                pol = (effective_policies or {}).get(h) or {}
                if not mode or (entry.get("seat_sessions") and h not in entry["seat_sessions"]):
                    seat_caps[h] = {
                        "execution_kind": "unavailable",
                        "available": False,
                        "reason": f"Not supported on {prov}",
                    }
                elif mode == "native_ui_only":
                    seat_caps[h] = {
                        "execution_kind": "native_ui_only",
                        "available": False,
                        "reason": entry.get("native_ui_hint") or "Native UI only",
                    }
                elif pol.get("blocked") and not entry.get("is_control"):
                    seat_caps[h] = {
                        "execution_kind": mode,
                        "available": False,
                        "reason": str(pol.get("reason") or "Access mode blocked"),
                    }
                else:
                    seat_caps[h] = {
                        "execution_kind": mode,
                        "available": bool(entry.get("available", True)),
                        "min_version": _PROVIDER_MIN_VERSIONS.get(prov, ""),
                    }
                    if entry.get("available", True):
                        any_ok = True
            entry["seat_capabilities"] = seat_caps
            if entry["execution_kind"] == "native_ui_only":
                entry["available"] = False
            elif not any_ok and any(c.get("enabled") for c in seat_configs):
                entry["mixed_or_unavailable"] = True
    return entries


SLASH_COMMANDS: List[Dict[str, Any]] = get_slash_commands(DEFAULT_LOCALE)

_NON_AGY_MANDATES: Dict[str, str] = {
    "goal": (
        "AUTONOMOUS GOAL MODE (`/goal`): Work thoroughly and autonomously until the stated objective is "
        "fully implemented AND verified with concrete evidence/tests. Do not stop early for intermediate "
        "check-ins unless truly blocked by missing credentials, permissions, or ambiguous destructive actions."
    ),
    "plan": (
        "PLANNING MODE (`/plan`): Explore the relevant codebase/files first, clarify any critical assumptions, "
        "and produce a concise, concrete, step-by-step implementation and verification plan before editing."
    ),
    "grill-me": (
        "DESIGN INTERVIEW MODE (`/grill-me`): Interview the user to resolve key design decisions — ask focused "
        "questions with a concrete recommended default for each before jumping into implementation."
    ),
    "compact": (
        "COMPACT MODE (`/compact`): Summarize the essential decisions, verified facts, open issues, and current "
        "project state concisely so the shared context stays crisp."
    ),
    "review": (
        "INDEPENDENT REVIEW MODE (`/review`): Audit the latest changes/proposals skeptically against primary code "
        "and test evidence. Prioritize concrete bugs, regressions, edge cases, and missing verification."
    ),
    "boost": (
        "DEEP REASONING MODE (`/boost`): Apply rigorous multi-perspective analysis, check counter-hypotheses "
        "and edge cases against primary evidence, and verify every conclusion thoroughly."
    ),
    "teamwork": (
        "TEAMWORK MODE (`/teamwork`): Decompose the task into clear workstreams, coordinate cleanly with peer "
        "participants in this room, and verify each piece rigorously."
    ),
    "swarm": (
        "SWARM MODE (`/swarm`): Break the problem into parallelizable slices, delegate or execute systematically, "
        "and cross-verify results before reporting completion."
    ),
    "research": (
        "STRUCTURED RESEARCH MODE (`/research`): Gather primary evidence, verify claims against files/tests, "
        "explicitly record counter-findings and evidence limits."
    ),
    "brainstorm": (
        "BRAINSTORM MODE (`/brainstorm`): Generate concrete alternatives, compare trade-offs explicitly, and "
        "propose testable next experiments."
    ),
    "learn": (
        "LEARN MODE (`/learn`): Distill the key correction, invariant, or workflow into a concrete, reusable "
        "rule or skill proposal with exact file locations."
    ),
    "alien-science": (
        "ALIEN-SCIENCE SYNTHESIS MODE (`/alien-science`): Extract reusable mechanism atoms, recombine across "
        "domains, state falsifiable hypotheses explicitly, and avoid invented scores."
    ),
    "browser": (
        "BROWSER WORKFLOW MODE (`/browser`): Inspect and verify the requested web page or UI flow carefully."
    ),
    "btw": (
        "SIDE QUESTION (`/btw`, READ-ONLY): Answer this brief side question concisely "
        "without editing, creating, or deleting any files, running mutating commands, "
        "or altering active goals or Autopilot state."
    ),
}


@dataclass(frozen=True)
class ParsedSlashCommand:
    name: str
    arg: str
    subcommand: str
    raw_prompt: str
    action: str = "run"
    escaped: bool = False
    budget: Dict[str, Any] = field(default_factory=dict)
    error: str = ""
    leading_mentions: Tuple[str, ...] = ()
    params: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "name": self.name,
            "action": self.action,
            "arg": self.arg,
            "subcommand": self.subcommand,
        }
        if self.escaped:
            out["escaped"] = True
        if self.budget:
            out["budget"] = dict(self.budget)
        if self.params:
            out["params"] = dict(self.params)
        if self.error:
            out["error"] = self.error
        return out


_MAX_BUDGET_TOKENS = 1_000_000_000
_MAX_BUDGET_USD = 1_000_000.0
_MAX_BUDGET_SECONDS = 7 * 24 * 3600  # 7 days


def _parse_goal_budget(raw: str) -> Optional[Dict[str, Any]]:
    """Parse `/goal budget tokens=200k usd=5 time=2h` into finite, bounded, non-duplicate positive limits."""
    tokens = (raw or "").strip().split()
    if not tokens:
        return None
    parsed: Dict[str, Any] = {}
    for tok in tokens:
        if "=" not in tok:
            return None
        key, val = tok.split("=", 1)
        key = key.strip().lower()
        val = val.strip()
        if not val or len(val) > 24:
            return None
        if key in ("tokens", "token", "max_tokens"):
            if "tokens" in parsed:
                return None
            m = _TOKEN_QTY_RE.fullmatch(val)
            if not m:
                return None
            try:
                num = float(m.group("num"))
                unit = (m.group("unit") or "").lower()
                mult = 1_000 if unit == "k" else (1_000_000 if unit == "m" else 1)
                prod = num * mult
                if not math.isfinite(prod):
                    return None
                ival = int(round(prod))
            except (ValueError, OverflowError):
                logger.debug("goal budget value is not a number", exc_info=True)
                return None
            if ival <= 0 or ival > _MAX_BUDGET_TOKENS:
                return None
            parsed["tokens"] = ival
        elif key in ("usd", "cost", "max_usd"):
            if "usd" in parsed:
                return None
            try:
                fval = float(val)
            except (ValueError, OverflowError):
                logger.debug("goal budget value is not a number", exc_info=True)
                return None
            if not math.isfinite(fval) or fval <= 0 or fval > _MAX_BUDGET_USD:
                return None
            rounded = round(fval, 6)
            if rounded <= 0.0:
                return None
            parsed["usd"] = rounded
        elif key in ("time", "duration", "seconds", "secs", "minutes", "mins", "hours", "hrs"):
            if "seconds" in parsed:
                return None
            m = _TIME_QTY_RE.fullmatch(val)
            if not m:
                return None
            try:
                num = float(m.group("num"))
                unit = (m.group("unit") or "").lower()
                if not unit:
                    if key in ("minutes", "mins"):
                        unit = "m"
                    elif key in ("hours", "hrs"):
                        unit = "h"
                    else:
                        unit = "s"
                mult = 3600 if unit == "h" else (60 if unit == "m" else 1)
                prod = num * mult
                if not math.isfinite(prod):
                    return None
                sval = int(round(prod))
            except (ValueError, OverflowError):
                logger.debug("goal budget value is not a number", exc_info=True)
                return None
            if sval <= 0 or sval > _MAX_BUDGET_SECONDS:
                return None
            parsed["seconds"] = sval
        else:
            return None
    return parsed or None


def _parse_review_args(raw: str) -> Tuple[str, Dict[str, Any], str]:
    """Parse `/review [uncommitted|branch <ref>|commit <sha>|ultrareview|<custom>]`."""
    text = (raw or "").strip()
    if not text or text.lower() == "uncommitted":
        return "uncommitted", {"review_target": {"type": "uncommittedChanges"}}, ""
    parts = text.split(None, 1)
    head = parts[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""
    if head == "branch":
        if not rest:
            return "invalid", {}, "Missing branch reference after `/review branch` (e.g. `/review branch main`)."
        return "branch", {"review_target": {"type": "baseBranch", "branch": rest}}, ""
    if head == "commit":
        if not rest:
            return "invalid", {}, "Missing commit SHA after `/review commit` (e.g. `/review commit HEAD~1`)."
        return "commit", {"review_target": {"type": "commit", "sha": rest}}, ""
    if head == "ultrareview":
        return "ultrareview", {"review_target": {"type": "custom", "instructions": rest or "Deep skeptical ultrareview of all uncommitted changes"}, "ultrareview": True}, ""
    return "custom", {"review_target": {"type": "custom", "instructions": text}}, ""


def _parse_rewind_args(raw: str) -> Tuple[str, Dict[str, Any], str]:
    """Parse `/rewind [seq] [chat|files]`."""
    tokens = (raw or "").strip().split()
    target_seq: Optional[int] = None
    scope = "chat_only"
    for tok in tokens:
        low = tok.lower()
        if low in ("chat", "history", "chat_only", "history_only"):
            scope = "chat_only"
        elif low in ("files", "all", "chat_and_files", "history_and_files", "+files"):
            scope = "chat_and_files"
        elif tok.isdigit():
            target_seq = int(tok)
        else:
            return "invalid", {}, f"Unrecognized `/rewind` argument `{tok}`. Use `/rewind [seq] [chat|files]`."
    return "preview", {"target_seq": target_seq, "rewind_scope": scope}, ""


def parse_slash_command(prompt: str) -> Optional[ParsedSlashCommand]:
    """Parse a leading `/command` (optionally preceded by `@mentions`)."""
    text = (prompt or "").strip()
    if not text:
        return None
    m = _SLASH_RE.match(text)
    if not m:
        return None
    mentions_raw = m.group("mentions") or ""
    leading_mentions = tuple(tok.lower() for tok in _MENTION_TOKEN_RE.findall(mentions_raw))
    name = m.group("cmd").lower()
    arg = (m.group("arg") or "").strip()
    subcommand = ""
    action = "run"
    escaped = False
    budget: Dict[str, Any] = {}
    params: Dict[str, Any] = {}
    error = ""

    if name in NATIVE_UI_ONLY_SLASH:
        action = "native_ui_only"
        subcommand = name
    elif name == "goal":
        if not arg:
            action = "status"
            subcommand = "status"
        else:
            parts = arg.split(None, 1)
            head = parts[0].lower()
            rest = parts[1].strip() if len(parts) > 1 else ""
            if head == "--":
                if not rest:
                    action = "invalid"
                    error = "Missing goal objective after `/goal --`."
                else:
                    action = "start"
                    arg = rest
                    escaped = True
            elif head == "status":
                if rest:
                    action = "invalid"
                    subcommand = "status"
                    error = "Unexpected arguments after `/goal status`. Use `/goal status` or `/goal -- <objective>`."
                else:
                    action = "status"
                    subcommand = "status"
                    arg = ""
            elif head == "pause":
                if rest:
                    action = "invalid"
                    subcommand = "pause"
                    error = "Unexpected arguments after `/goal pause`. Use `/goal pause` or `/goal -- <objective>`."
                else:
                    action = "pause"
                    subcommand = "pause"
                    arg = ""
            elif head == "clear":
                if rest:
                    action = "invalid"
                    subcommand = "clear"
                    error = "Unexpected arguments after `/goal clear`. Use `/goal clear` or `/goal -- <objective>`."
                else:
                    action = "clear"
                    subcommand = "clear"
                    arg = ""
            elif head == "resume":
                if not rest:
                    action = "resume"
                    subcommand = "resume"
                    arg = ""
                elif len(rest.split()) == 1 and _GOAL_ID_RE.fullmatch(rest):
                    action = "resume"
                    subcommand = "resume"
                    arg = rest
                else:
                    action = "invalid"
                    subcommand = "resume"
                    error = "Invalid `/goal resume` syntax. Use `/goal resume [goal_id]` or `/goal -- <objective>`."
            elif head == "budget":
                parsed_budget = _parse_goal_budget(rest)
                if parsed_budget is None:
                    action = "invalid"
                    subcommand = "budget"
                    error = "Invalid `/goal budget` syntax. Example: `/goal budget tokens=200k usd=5 time=2h`."
                else:
                    action = "budget"
                    subcommand = "budget"
                    arg = rest
                    budget = parsed_budget
            else:
                action = "start"
                subcommand = ""
    elif name == "review":
        sub, r_params, r_err = _parse_review_args(arg)
        if sub == "invalid":
            action = "invalid"
            error = r_err
        else:
            subcommand = sub
            params = r_params
    elif name == "rewind":
        sub, rw_params, rw_err = _parse_rewind_args(arg)
        if sub == "invalid":
            action = "invalid"
            error = rw_err
        else:
            action = "rewind"
            subcommand = rw_params["rewind_scope"]
            params = rw_params
    elif name == "worktree":
        parts = arg.split(None, 1) if arg else []
        sub = parts[0].lower() if parts else "status"
        rest = parts[1].strip() if len(parts) > 1 else ""
        if sub not in ("status", "create", "diff", "apply", "prune", "enable", "disable"):
            action = "invalid"
            error = f"Unknown `/worktree` subcommand `{sub}`. Expected: status|create|diff|apply|prune."
        else:
            action = sub
            subcommand = sub
            arg = rest
    elif name == "schedule":
        parts = arg.split(None, 1) if arg else []
        sub = parts[0].lower() if parts else "list"
        rest = parts[1].strip() if len(parts) > 1 else ""
        if sub not in ("list", "once", "cron", "pause", "resume", "delete"):
            action = "invalid"
            error = f"Unknown `/schedule` subcommand `{sub}`. Expected: list|once|cron|pause|resume|delete."
        else:
            action = sub
            subcommand = sub
            arg = rest
    elif name == "plan":
        clean_plan_arg = _MENTION_TOKEN_RE.sub("", arg).strip().lower()
        if clean_plan_arg in ("on", "off"):
            action = f"plan_{clean_plan_arg}"
            subcommand = clean_plan_arg
            arg = ""
    elif name in ("fork", "clear", "steer", "diff", "context", "usage", "tasks", "add-dir", "model", "effort", "mode", "skills", "agents", "mcp", "hooks"):
        action = name

    return ParsedSlashCommand(
        name=name,
        arg=arg,
        subcommand=subcommand,
        raw_prompt=text,
        action=action,
        escaped=escaped,
        budget=budget,
        error=error,
        leading_mentions=leading_mentions,
        params=params,
    )


def validate_slash_dispatch(
    parsed: ParsedSlashCommand,
    targets: Sequence[Dict[str, Any]],
    *,
    worktrees_enabled: bool = True,
    catalog: Optional[Sequence[Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    """Pre-dispatch multi-seat capability guard (P1-C2).

    - Rejects `native_ui_only` commands with explicit native-UI guidance.
    - Never falls back a `is_control=True` command to `prompt_template`.
    - Validates mixed-seat support BEFORE appending any event or mutating any provider!
    """
    entries = catalog if catalog is not None else get_slash_commands(worktrees_enabled=worktrees_enabled)
    key = parsed.name
    if key == "plan" and parsed.action in ("plan_on", "plan_off"):
        key = "plan " + parsed.subcommand
    if key == "goal" and parsed.action not in ("start", "invalid"):
        key = "goal " + parsed.action
    spec = next((entry for entry in entries if entry["name"] == key), None)
    if spec is None:
        raise ValueError(f"Unknown slash command: /{parsed.name}")
    if parsed.action == "invalid":
        raise ValueError(parsed.error or f"Invalid `/{parsed.name}` syntax.")
    if parsed.action == "native_ui_only" or (spec and spec.get("execution_kind") == "native_ui_only"):
        hint = (spec or {}).get("native_ui_hint") or "Open this menu directly in your native host CLI/Desktop UI."
        raise ValueError(f"`/{parsed.name}` is `native_ui_only` and cannot run headless. {hint}")
    if parsed.name == "worktree" and not worktrees_enabled and (parsed.subcommand or "status") not in ("status", "enable", "disable"):
        raise ValueError("`/worktree` is currently disabled / phase-gated.")
    is_worktree_control = parsed.name == "worktree" and (parsed.subcommand or "status") in ("status", "enable", "disable")
    for cfg in targets:
        handle = cfg["handle"]
        mode = spec["provider_modes"].get(cfg["provider"])
        seat = (spec.get("seat_capabilities") or {}).get(handle, {})
        if not mode or mode == "native_ui_only" or (seat.get("available") is False and not is_worktree_control):
            raise ValueError(f"`/{parsed.name}` unavailable for @{handle}: {seat.get('reason') or cfg['provider']}")
    if spec.get("is_control"):
        p_modes = spec.get("provider_modes") or {}
        if parsed.name == "steer":
            unsupported = [
                f"@{c['handle']} ({c.get('provider')})"
                for c in targets
                if p_modes.get(str(c.get("provider") or "")) != "native"
            ]
            if unsupported:
                raise ValueError(
                    f"`/steer` is a native mid-turn control command (never falls back to a prompt template) "
                    f"and is unsupported on: {', '.join(unsupported)}."
                )
        if spec.get("requires_single_seat") and len(targets) != 1 and parsed.name not in ("goal",):
            raise ValueError(
                f"`/{parsed.name}` requires exactly one target seat (currently targeted: "
                f"{', '.join('@' + c['handle'] for c in targets)})."
            )
    return spec


def format_prompt_for_provider(
    projected_text: str,
    *,
    provider: str,
    slash: Optional[ParsedSlashCommand],
) -> str:
    """Adapt a projected Concile prompt so each provider activates its native slash mode."""
    if slash is None:
        return projected_text

    if slash.name == "goal" and slash.action != "start":
        if provider == "antigravity" and slash.subcommand == "clear":
            return (
                "[Concile Slash Notice: `/goal clear` — previous autonomous goal cleared by user.]\n\n"
                + projected_text
            )
        return projected_text

    # Antigravity (`agy --print`) scans the entire `--print` payload when slash expansion is active (I8 / D4).
    # Pass ONLY the validated native command (NEVER concatenated raw peer history!) and reject embedded slash quotes.
    if provider == "antigravity" and slash.name in AGY_NATIVE_SLASH:
        if slash.name == "goal" and slash.escaped:
            raise ValueError(
                "Escaped `/goal -- <objective>` is unavailable on Antigravity native `--print` transport "
                "(literal escape semantics are unverified; use Codex structured `thread/goal/set`)."
            )
        embedded = find_embedded_agy_slash(slash.arg)
        if embedded:
            raise ValueError(
                f"Embedded slash command `{embedded}` inside native Antigravity `/{slash.name}` argument is "
                f"unavailable on `agy --print` (unanchored body scanner lacks a separate literal field)."
            )
        return f"/{slash.name} {slash.arg}".strip()

    # Claude native `/goal` (P1-C4 / D4): pass `/goal <objective>` cleanly with user-level context separated.
    if provider == "claude" and slash.name == "goal" and slash.action == "start":
        return f"/goal {slash.arg}"

    if provider == "codex" and slash.name == "grill-me":
        return ("Conduct a design interview. Use the request_user_input tool to ask focused questions "
                "and wait for the user's choices before summarizing the decisions.\n\n" + projected_text)

    mandate = _NON_AGY_MANDATES.get(slash.name)
    if not mandate:
        return projected_text
    return f"[{mandate}]\n\n{projected_text}"
