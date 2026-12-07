"""Commands that run as a provider turn (native or as a prompt template): `/browser`, `/review`, `/plan`,
`/grill-me`, `/boost`, and `/discuss`, `/stop`, which the turn planner routes (`turns.plan.route_send`)."""

from __future__ import annotations

from typing import Tuple

from concile.slash.spec import MENTION_TOKEN_RE, SlashArgs, SlashCommandSpec, invalid


def parse_review(_name: str, arg: str) -> SlashArgs:
    """`/review [uncommitted|branch <ref>|commit <sha>|ultrareview|<custom>]`."""
    text = (arg or "").strip()
    if not text or text.lower() == "uncommitted":
        return SlashArgs(arg=arg, subcommand="uncommitted", params={"review_target": {"type": "uncommittedChanges"}})
    parts = text.split(None, 1)
    head = parts[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""
    if head == "branch":
        if not rest:
            return invalid("Missing branch reference after `/review branch` (e.g. `/review branch main`).", arg=arg)
        return SlashArgs(arg=arg, subcommand="branch", params={"review_target": {"type": "baseBranch", "branch": rest}})
    if head == "commit":
        if not rest:
            return invalid("Missing commit SHA after `/review commit` (e.g. `/review commit HEAD~1`).", arg=arg)
        return SlashArgs(arg=arg, subcommand="commit", params={"review_target": {"type": "commit", "sha": rest}})
    if head == "ultrareview":
        target = {"type": "custom", "instructions": rest or "Deep skeptical ultrareview of all uncommitted changes"}
        return SlashArgs(arg=arg, subcommand="ultrareview", params={"review_target": target, "ultrareview": True})
    return SlashArgs(arg=arg, subcommand="custom", params={"review_target": {"type": "custom", "instructions": text}})


def parse_plan(_name: str, arg: str) -> SlashArgs:
    """`/plan on|off` switches plan mode (the `plan on` / `plan off` entries); `/plan [task]` is a turn."""
    clean_plan_arg = MENTION_TOKEN_RE.sub("", arg).strip().lower()
    if clean_plan_arg in ("on", "off"):
        return SlashArgs(arg="", action=f"plan_{clean_plan_arg}", subcommand=clean_plan_arg)
    return SlashArgs(arg=arg)


_MANDATE_BROWSER = "BROWSER WORKFLOW MODE (`/browser`): Inspect and verify the requested web page or UI flow carefully."

BROWSER = SlashCommandSpec(
    name="browser", family="control", execution_kind="prompt_template", insert="/browser ",
    mandate=_MANDATE_BROWSER,
    help={
        "en": {"usage": "/browser <task or url>", "description": "Web inspection / browser workflow task.", "badges": ["AGY native", "All"]},
        "zh-TW": {"usage": "/browser <任務或網址>", "description": "網頁檢視與瀏覽器自動化工作流程。", "badges": ["AGY 原生", "全部"]},
        "de": {"usage": "/browser <Aufgabe oder URL>", "description": "Web-Inspektion und Browser-Workflow.", "badges": ["AGY nativ", "Alle"]},
    },
)

_MANDATE_REVIEW = (
    "INDEPENDENT REVIEW MODE (`/review`): Audit the latest changes/proposals skeptically against primary code"
    " and test evidence. Prioritize concrete bugs, regressions, edge cases, and missing verification."
)

REVIEW = SlashCommandSpec(
    name="review", family="control", execution_kind="native", insert="/review ",
    parser=parse_review,
    mandate=_MANDATE_REVIEW,
    help={
        "en": {"usage": "/review [uncommitted|branch <ref>|commit <sha>|ultrareview|focus]", "description": "Independent code and diff review (Codex native review/start + structured review workflow).", "badges": ["Codex native", "All"]},
        "zh-TW": {"usage": "/review [uncommitted|branch <ref>|commit <sha>|ultrareview|焦點]", "description": "獨立程式碼與差異審查（Codex 原生 review/start + 所有供應商）。", "badges": ["Codex 原生", "全部"]},
        "de": {"usage": "/review [uncommitted|branch <Ref>|commit <SHA>|ultrareview|Fokus]", "description": "Unabhängiges Code- und Diff-Review (Codex nativ review/start + alle Provider).", "badges": ["Codex nativ", "Alle"]},
    },
)

DISCUSS = SlashCommandSpec(
    name="discuss", family="control", execution_kind="concile", insert="/discuss ",
    is_control=True,
    help={
        "en": {"usage": "/discuss [prompt]", "description": "Discussion round: all active participants respond directly to each other's replies.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/discuss [引導]", "description": "互相討論回合：所有啟用中的成員直接針對彼此的回覆進行回應。", "badges": ["Concile"]},
        "de": {"usage": "/discuss [Impuls]", "description": "Diskussionsrunde: Alle aktiven Teilnehmer reagieren direkt aufeinander.", "badges": ["Concile"]},
    },
)

STOP = SlashCommandSpec(
    name="stop", family="control", execution_kind="concile", insert="/stop",
    is_control=True,
    help={
        "en": {"usage": "/stop [@seat]", "description": "Immediately stop a targeted seat or all running and queued agents in this room.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/stop [@seat]", "description": "立即停止指定成員或此房間內所有執行中與排隊中的代理。", "badges": ["Concile"]},
        "de": {"usage": "/stop [@seat]", "description": "Stoppt sofort einen gezielten Seat oder alle laufenden und eingereihten Agenten.", "badges": ["Concile"]},
    },
)

_MANDATE_PLAN = (
    "PLANNING MODE (`/plan`): Explore the relevant codebase/files first, clarify any critical assumptions, "
    "and produce a concise, concrete, step-by-step implementation and verification plan before editing."
)

PLAN = SlashCommandSpec(
    name="plan", family="inspection", execution_kind="native", insert="/plan ",
    parser=parse_plan,
    mandate=_MANDATE_PLAN,
    help={
        "en": {"usage": "/plan [on|off|<task>]", "description": "Switch supported seats to plan mode or draft a verifiable implementation plan.", "badges": ["AGY native", "Claude native", "All"]},
        "zh-TW": {"usage": "/plan [on|off|<任務>]", "description": "切換支援的成員至規劃模式，或產出可驗證的實作計畫。", "badges": ["AGY 原生", "Claude 原生", "全部"]},
        "de": {"usage": "/plan [on|off|<Aufgabe>]", "description": "Schaltet unterstützte Seats in den Plan-Modus oder erstellt einen prüfbaren Plan.", "badges": ["AGY nativ", "Claude nativ", "Alle"]},
    },
)

_MANDATE_GRILL_ME = (
    "DESIGN INTERVIEW MODE (`/grill-me`): Interview the user to resolve key design decisions — ask focused "
    "questions with a concrete recommended default for each before jumping into implementation."
)

GRILL_ME = SlashCommandSpec(
    name="grill-me", family="inspection", execution_kind="native", insert="/grill-me ",
    mandate=_MANDATE_GRILL_ME,
    help={
        "en": {"usage": "/grill-me [topic]", "description": "Resolve design decisions via structured interview (`requestUserInput` where supported).", "badges": ["AGY native", "All"]},
        "zh-TW": {"usage": "/grill-me [主題]", "description": "透過結構化訪談釐清設計決策（支援時使用 requestUserInput）。", "badges": ["AGY 原生", "全部"]},
        "de": {"usage": "/grill-me [Thema]", "description": "Design-Entscheidungen im strukturierten Interview klären (`requestUserInput` wo unterstützt).", "badges": ["AGY nativ", "Alle"]},
    },
)

_MANDATE_BOOST = (
    "DEEP REASONING MODE (`/boost`): Apply rigorous multi-perspective analysis, check counter-hypotheses and "
    "edge cases against primary evidence, and verify every conclusion thoroughly."
)

BOOST = SlashCommandSpec(
    name="boost", family="inspection", execution_kind="native", insert="/boost ",
    long_horizon=True,
    mandate=_MANDATE_BOOST,
    help={
        "en": {"usage": "/boost <task>", "description": "Deep multi-perspective reasoning, strategy, and rigorous verification.", "badges": ["AGY native", "All"]},
        "zh-TW": {"usage": "/boost <任務>", "description": "深度多角度推理、策略規劃與嚴格驗證。", "badges": ["AGY 原生", "全部"]},
        "de": {"usage": "/boost <Aufgabe>", "description": "Tiefes Multi-Perspektiven-Reasoning, Strategie und strenge Verifikation.", "badges": ["AGY nativ", "Alle"]},
    },
)

SPECS: Tuple[SlashCommandSpec, ...] = (BROWSER, REVIEW, DISCUSS, STOP, PLAN, GRILL_ME, BOOST)
