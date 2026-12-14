"""Autonomous multi-round continuation (Autopilot) and Auto-Compact policies for Concile.

Pure Python 3.9+ standard library, strictly acyclic (depends only on `i18n`, `orchestrator_common`,
`db_schema` for the single `VALID_AUTO_MODES` definition, and the adapter-free provider leaf
`providers.drivers` for the Auto-Compact capabilities).
Implements Jidoka-Andon safety stops, cross-seat Quorum termination, workspace-delta stagnation
detection, peer-handoff / blocker-discussion routing, and threshold-based Auto-Compact with
post-compact baseline tracking.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Literal, Mapping, Optional, Sequence, Set, Tuple, TypedDict, Union

from concile.db_schema import (
    MAX_ADAPTER_RESPONSE_CHARS,
    UNLIMITED_AUTO_MAX_ROUNDS,
    VALID_AUTO_MODES,
    clamp_auto_max_rounds as clamp_auto_max_rounds,
)
from concile.event_log_write import MAX_EVENT_CHARS
from concile.i18n import SUPPORTED_LOCALES, t
from concile.orchestrator_common import _MENTION_RE
from concile.log import get_logger
from concile.providers.base import Capabilities
from concile.providers.context_policy import ContextProfile
from concile.providers.drivers import default_capabilities
from concile.redaction import redact_text
from concile.reply_text import control_text, keep_ends, status_fields

logger = get_logger(__name__)

DEFAULT_ROLLING_GRACE_S = 3.0

DEFAULT_COMPACT_WINDOW_PCT = float(ContextProfile.compact_percent)
DEFAULT_COMPACT_EMERGENCY_PCT = 90.0
DEFAULT_COMPACT_EMERGENCY_COOLDOWN_S = 60.0
DEFAULT_COMPACT_ACTIVE_TOKENS = ContextProfile.active_tokens
DEFAULT_COMPACT_TOTAL_DELTA = 3_500_000
DEFAULT_COMPACT_CACHE_DELTA = 45_000_000
DEFAULT_COMPACT_COOLDOWN_S = 300.0

_TRAILING_STATUS_TAG_RE = re.compile(
    r"\s*`?\[CONCILE_STATUS\s+[^\]]+\]`?\s*$",
    re.IGNORECASE,
)
_STATUS_ALIASES = {
    "continue": "continue",
    "working": "continue",
    "next": "continue",
    "more": "continue",
    "in_progress": "continue",
    "discuss": "discuss",
    "blocker": "discuss",
    "blocked": "discuss",
    "disagree": "discuss",
    "review": "discuss",
    "handoff": "handoff",
    "delegate": "handoff",
    "done": "done",
    "agree": "done",
    "agreed": "done",
    "consensus": "done",
    "complete": "done",
    "completed": "done",
    "finished": "done",
    "need_human": "need_human",
    "human": "need_human",
    "ask_user": "need_human",
    "escalate": "need_human",
}

_TIMEOUT_ERR_RE = re.compile(
    r"(?:timed?\s*out|exceeded\s+(?:its\s+deadline|the\s+total\s+time\s+limit|total\s+timeout|idle\s+timeout)|"
    r"zeitlimit|gesamtlimit|ohne\s+aktivit[äa]t|超過總時間上限|已無活動達)",
    re.IGNORECASE,
)

_NEED_HUMAN_RE = re.compile(
    r"(?:\b(?:please\s+confirm|need\s+your\s+(?:input|decision|approval)|which\s+option\s+do\s+you\s+prefer|"
    r"waiting\s+for\s+(?:user|human)|cannot\s+proceed\s+without\s+your)\b|"
    r"\b(?:soll\s+ich\b.*\?|möchtest\s+du\b.*\?|bitte\s+(?:bestätige|entscheide)|"
    r"brauche\s+deine\s+entscheidung)\b|請確認|需要你的決定)",
    re.IGNORECASE,
)

_CONTINUE_HINT_RE = re.compile(
    r"(?:\b(?:next\s+step|i\s+will\s+now|i(?:'ll|\s+will)\s+(?:continue|implement|test|check|run|build)|"
    r"remaining\s+(?:work|items|tasks)|still\s+open|open\s+acceptance)\b|"
    r"\b(?:als\s+nächstes|ich\s+(?:baue|prüfe|teste|setze|mache)\s+(?:parallel|weiter|jetzt|als\s+nächstes)|"
    r"offener?\s+(?:abnahmepunkt|punkt|schritt)|noch\s+offen|fahre\s+fort)\b|接下來|下一步|繼續)",
    re.IGNORECASE,
)

_DONE_HINT_RE = re.compile(
    r"(?:\b(?:all\s+(?:done|complete|completed|tests\s+pass(?:ed|ing)?)|task\s+is\s+complete|"
    r"implementation\s+is\s+complete|nothing\s+left\s+to\s+do|ready\s+for\s+review)\b|"
    r"\b(?:vollständig\s+(?:umgesetzt|abgeschlossen|erledigt)|alles\s+(?:fertig|erledigt|grün)|"
    r"wir\s+sind\s+uns\s+einig|stimme\s+(?:dir\s+)?(?:voll\s+)?zu|einverstanden)\b|全部完成|已達成共識)",
    re.IGNORECASE,
)

_DISAGREE_HINT_RE = re.compile(
    r"(?:\b(?:disagree|blocker|counterexample|contradiction|bug\s+found|cannot\s+agree|"
    r"needs?\s+discussion|hold\s+on)\b|"
    r"\b(?:widerspruch|einwand|blocker|gegenbeispiel|stimme\s+nicht\s+zu|müssen\s+wir\s+klären|"
    r"hakt\s+es|problem\s+gefunden)\b|反對|分歧|阻塞)",
    re.IGNORECASE,
)


def normalize_auto_mode(raw: Any, default: str = "off") -> str:
    val = str(raw or "").strip().lower()
    if val in VALID_AUTO_MODES:
        return val
    return default if default in VALID_AUTO_MODES else "off"


def round_cap_reached(round_num: int, max_rounds: int) -> bool:
    """True once `round_num` hits the hard round cap; never for an unlimited (0) cap."""
    return max_rounds != UNLIMITED_AUTO_MAX_ROUNDS and round_num >= max_rounds


def round_cap_label(max_rounds: int) -> str:
    """The round cap as shown in `Round n/<cap>` texts: the number, or `∞` for an unlimited cap."""
    return "\u221e" if max_rounds == UNLIMITED_AUTO_MAX_ROUNDS else str(max_rounds)


def format_reset_time(reset_at: float) -> str:
    """A usage-limit reset time (epoch seconds) in the worker's local time, for the Autopilot stop note."""
    return time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(reset_at)).strip()


def build_autopilot_instruction(
    auto_mode: str,
    *,
    round_num: int,
    max_rounds: int,
    phase: str,
    peer_handles: Sequence[str],
    in_flight_handles: Sequence[str] = (),
    late_result_handles: Sequence[str] = (),
) -> str:
    """Return compact machine-readable status footer instructions for active autopilot turns."""
    clean_mode = normalize_auto_mode(auto_mode)
    if clean_mode == "off":
        return ""
    peers_txt = ", ".join(f"@{h}" for h in peer_handles) if peer_handles else "peers"
    if clean_mode == "consensus" or phase == "discuss":
        goal_line = (
            f"Autopilot Round {round_num}/{round_cap_label(max_rounds)} (Discussion -> Consensus with {peers_txt}): "
            "Respond directly to peers. Use `status=done` ONLY when you agree on the concrete plan/verdict with no open blockers; "
            "use `status=discuss` if disagreement, risks, or open peer questions remain; "
            "use `status=need_human` ONLY if a human decision or missing secret/access blocks progress."
        )
        if clean_mode == "complete":
            goal_line += " Use `status=continue` if you agree and still have implementation/testing work to execute next."
    else:
        goal_line = (
            f"Autopilot Round {round_num}/{round_cap_label(max_rounds)} (Autonomous Execution -> Until Done with {peers_txt}): "
            "Execute concrete progress now instead of only proposing. "
            "Use `status=continue` if more work/verification remains for you; "
            "use `status=discuss` or `status=handoff to=@peer` if you hit a blocker, need peer review, or want to discuss a finding; "
            "use `status=done` ONLY when your part is verified complete; "
            "use `status=need_human` ONLY if a human decision is strictly required. "
            "End your turn after the status line. Report long-running jobs and their state instead of polling indefinitely."
        )
    notes: List[str] = []
    busy_list = [h for h in dict.fromkeys(in_flight_handles or ()) if h]
    if busy_list:
        busy_txt = ", ".join(f"@{h}" for h in busy_list)
        notes.append(
            f"Note: {busy_txt} is still working in the background — continue independently without duplicating its work "
            "or waiting on it. End this turn when you need a peer. An explicit discuss or handoff to a busy peer "
            "may reach an earlier turn through live steering. Otherwise the peer can read it in later context. "
            "Do not assume delivery or start work that depends on an unanswered question."
        )
    late_list = [h for h in dict.fromkeys(late_result_handles or ()) if h]
    if late_list:
        late_txt = ", ".join(f"@{h}" for h in late_list)
        notes.append(
            f"Note: Background result from {late_txt} just arrived — review and integrate its findings before declaring `status=done`."
        )
    extra_block = ("\n" + "\n".join(notes)) if notes else ""
    return (
        goal_line
        + extra_block
        + '\nEnd your reply with this exact single status line:\n'
        + '[CONCILE_STATUS status=continue|discuss|handoff|done|need_human to=@peer reason="brief reason"]'
    )


def strip_control_footer(text: str) -> str:
    """Remove only a trailing `[CONCILE_STATUS ...]` footer (leaves fenced code blocks intact)."""
    if not text:
        return ""
    return _TRAILING_STATUS_TAG_RE.sub("", text).rstrip()


def _resolve_peer_handles(raw_to: str, enabled_handles: Sequence[str], self_handle: str) -> List[str]:
    if not raw_to:
        return []
    by_lower = {h.lower(): h for h in enabled_handles}
    out: List[str] = []
    for tok in re.split(r"[\s,;]+", raw_to.strip()):
        clean = tok.lstrip("@").strip().lower()
        if not clean or clean in ("none", "null", "peer", "peers"):
            continue
        if clean in ("all", "alle", "everyone"):
            return [h for h in enabled_handles if h != self_handle]
        matched = by_lower.get(clean)
        if matched and matched != self_handle and matched not in out:
            out.append(matched)
    return out


def parse_seat_signal(
    text: str,
    *,
    handle: str,
    enabled_handles: Sequence[str],
    mode: str,
    ok: bool = True,
    error: str = "",
    seat_status: str = "",
    timed_out: bool = False,
    user_stopped: bool = False,
    failure_class: str = "",
    reset_at: Optional[float] = None,
    control_fields: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Parse structured `[CONCILE_STATUS ...]` marker or derive a deterministic fallback signal.

    A failed seat is a usage limit exactly when its driver classified it so (`failure_class`, the
    `ProviderFailure.cls` of the seat result; plan 5D): the error text is never matched for it.
    """
    if not ok:
        low_status = str(seat_status or "").strip().lower()
        if user_stopped or low_status == "cancelled":
            return {"status": "cancelled", "to": [], "reason": error[:200], "explicit": False}
        if timed_out or _TIMEOUT_ERR_RE.search(str(error or "")):
            return {"status": "timeout", "to": [], "reason": error[:200], "explicit": False}
        if failure_class == "usage_limit":
            return {"status": "usage_limit", "to": [], "reason": error[:200], "explicit": False,
                    **({"reset_at": float(reset_at)} if reset_at is not None else {})}
        return {"status": "error", "to": [], "reason": error[:200], "explicit": False}

    raw_text = control_text(str(text or ""))
    footer = _TRAILING_STATUS_TAG_RE.fullmatch(raw_text.rstrip().rpartition("\n")[2])
    fields = status_fields(footer.group()) if footer and control_fields is None else control_fields
    if fields:
        raw_status = fields.get("status", "").lower()
        norm_status = _STATUS_ALIASES.get(raw_status, "")
        if norm_status:
            targets = _resolve_peer_handles(fields.get("to", ""), enabled_handles, handle)
            if norm_status == "handoff" and not targets:
                norm_status = "discuss"
            # Human decisions need the final question. Keep routine peer signals compact.
            limit = MAX_ADAPTER_RESPONSE_CHARS if norm_status == "need_human" else 240
            reason = redact_text(fields.get("reason", ""))
            return {
                "status": norm_status,
                "to": targets,
                "reason": keep_ends(reason, limit),
                "explicit": True,
            }

    # Deterministic heuristic fallback when a provider omits the machine footer.
    # If the adapter rejected a clipped control block, a mention inside that
    # same block must not become an implicit request through fallback parsing.
    tail = "" if control_fields == {} and footer else raw_text[-1400:]
    by_lower = {h.lower(): h for h in enabled_handles}
    mentioned_peers: List[str] = []
    for m in _MENTION_RE.finditer(tail):
        tok = m.group(1).lower().rstrip(".")
        matched = by_lower.get(tok)
        if matched and matched != handle and matched not in mentioned_peers:
            mentioned_peers.append(matched)

    if _NEED_HUMAN_RE.search(tail):
        return {"status": "need_human", "to": [], "reason": "human_question_detected", "explicit": False}

    if mode == "discuss":
        if _DISAGREE_HINT_RE.search(tail) or (mentioned_peers and "?" in tail):
            return {"status": "discuss", "to": mentioned_peers, "reason": "open_discussion", "explicit": False}
        if _DONE_HINT_RE.search(tail) and not _CONTINUE_HINT_RE.search(tail):
            return {"status": "done", "to": [], "reason": "agreement_detected", "explicit": False}
        if _CONTINUE_HINT_RE.search(tail):
            return {"status": "continue", "to": mentioned_peers, "reason": "next_work_detected", "explicit": False}
        return {"status": "done", "to": [], "reason": "no_objection", "explicit": False}

    # Execution / complete mode fallback
    if _DISAGREE_HINT_RE.search(tail):
        return {"status": "discuss", "to": mentioned_peers, "reason": "blocker_detected", "explicit": False}
    if mentioned_peers and ("?" in tail or "prüf" in tail.lower() or "review" in tail.lower() or "greif dir" in tail.lower()):
        return {"status": "discuss", "to": mentioned_peers, "reason": "peer_handoff_detected", "explicit": False}
    if _CONTINUE_HINT_RE.search(tail):
        return {"status": "continue", "to": [], "reason": "next_step_detected", "explicit": False}
    if _DONE_HINT_RE.search(tail):
        return {"status": "done", "to": [], "reason": "completion_detected", "explicit": False}
    return {"status": "continue", "to": [], "reason": "jidoka_default_continue", "explicit": False}


_ROUND_PREFIX_RE = re.compile(r"^\s*(?:round|runde|step|schritt)\s+\d+(?:\s*/\s*\d+)?\s*[:\-–—]?\s*", re.IGNORECASE)
_STANDALONE_NUM_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_GENERIC_PROGRESS_REASONS = frozenset({
    "",
    "thinking",
    "same blocker",
    "jidoka_default_continue",
    "open_discussion",
    "next_work_detected",
    "blocker_detected",
    "peer_handoff_detected",
    "agreement_detected",
    "no_objection",
})


def _normalize_progress_reason(reason: str) -> str:
    cleaned = _ROUND_PREFIX_RE.sub("", str(reason or "").strip().lower())
    # Collapse bare counters ("attempt 1" vs "attempt 2") so trivial counter bumps cannot bypass stagnation.
    cleaned = _STANDALONE_NUM_RE.sub("#", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:160]


def _build_progress_signature(
    signals: Dict[str, Dict[str, Any]],
    results: Sequence[Dict[str, Any]],
) -> Tuple[str, bool]:
    """Build a compact per-round progress signature from active seat reasons and artifact basenames."""
    refs_by_seat: Dict[str, List[str]] = {}
    for item in results:
        h = str(item.get("handle") or "")
        ev = item["event"] if isinstance(item.get("event"), dict) else {}
        meta = ev["metadata"] if isinstance(ev.get("metadata"), dict) else {}
        raw_refs = meta.get("file_refs") if isinstance(meta.get("file_refs"), list) else []
        if h and raw_refs:
            names = sorted({str(p).replace("\\", "/").rsplit("/", 1)[-1] for p in raw_refs if p})[:16]
            if names:
                refs_by_seat[h] = names

    parts: List[str] = []
    has_substantive_reason = False
    for h in sorted(signals):
        sig = signals[h]
        st = str(sig.get("status") or "")
        norm_reason = _normalize_progress_reason(str(sig.get("reason") or ""))
        if (
            st in ("continue", "discuss")
            and sig.get("explicit")
            and len(norm_reason) >= 24
            and norm_reason not in _GENERIC_PROGRESS_REASONS
        ):
            has_substantive_reason = True
        ref_str = ",".join(refs_by_seat.get(h) or ())
        parts.append(f"{h}:{st}:{norm_reason}:{ref_str}")
    return "|".join(parts), has_substantive_reason


def _usage_limit_text(limited: Mapping[str, Optional[float]], locale: Optional[str], key: str) -> Dict[str, Any]:
    """`reason_text` (and `reset_at` when known) naming the usage-limited seats. They can go on once every one
    has reset: the latest reset time, known only if every limited seat reported one."""
    seats = ", ".join(f"@{h}" for h in limited)
    resets = list(limited.values())
    if any(r is None for r in resets):
        return {"reason_text": t(key, locale, seats=seats)}
    reset_at = max(r for r in resets if r is not None)
    return {"reset_at": reset_at, "reason_text": t(f"{key}_reset", locale, seats=seats, reset=format_reset_time(reset_at))}


_Action = Literal["stop_andon", "stop_done", "wait_inflight", "continue_discuss", "continue_work"]
_Mode = Literal["chat", "discuss"]


class _DecisionExtras(TypedDict, total=False):
    work_blockers: Dict[str, int]
    pending_discuss: bool
    progress_sig: str
    workspace_scan_capped: bool
    reset_at: float


class RoundDecision(_DecisionExtras):
    """Dictionary contract shared by the pure policy and the coordinator, including waits and stops."""

    action: _Action
    next_targets: List[str]
    next_mode: _Mode
    reason_code: str
    reason_text: str
    done_seats: Set[str]
    no_progress_streak: int
    stance_key: str
    pending_wakes: List[str]


def independent_step(*, mode: str, round_num: int, cap: int, streak: int, stance: str, done: Set[str],
                     requester: Optional[str], queued: bool, wakes: Sequence[str],
                     locale: Optional[str]) -> Optional[RoundDecision]:
    """One opportunity to work independently, never a bypass of a stop, cap or pending discussion."""
    if (not requester or mode != "complete" or not queued or requester in done or streak >= 2
            or round_cap_reached(round_num, cap)):
        return None
    return {
        "action": "continue_work", "next_targets": [requester], "next_mode": "chat",
        "reason_code": "peer_wait_expired",
        "reason_text": t("autopilot.peer.independent", locale, seat=requester),
        "done_seats": set(done), "no_progress_streak": streak, "stance_key": stance,
        "pending_wakes": list(wakes), "pending_discuss": True,
    }


def usage_limit_stop_decision(limited: Mapping[str, Optional[float]], *, done_seats: Set[str],
                              no_progress_streak: int, stance_key: str, locale: Optional[str]) -> RoundDecision:
    """Resumable `usage_limit` stop: no seat that is not usage-limited (`limited`: handle -> reset time) is left
    with work. The coordinator parks a limited seat while others can go on (`autopilot.seat_parked`)."""
    note = _usage_limit_text(limited, locale, "autopilot.stop.usage_limit")
    decision: RoundDecision = {
        "action": "stop_andon",
        "next_targets": [],
        "next_mode": "chat",
        "reason_code": "usage_limit",
        "reason_text": note["reason_text"],
        "done_seats": set(done_seats),
        "no_progress_streak": no_progress_streak,
        "stance_key": stance_key,
        "pending_wakes": [],
    }
    if "reset_at" in note:
        decision["reset_at"] = note["reset_at"]
    return decision


def parked_seat_note(limited: Mapping[str, Optional[float]], locale: Optional[str]) -> Dict[str, Any]:
    """Note text (and `reset_at` when known) for seats parked on a usage limit while the session goes on."""
    return _usage_limit_text(limited, locale, "autopilot.seat_parked")


def result_signal(item: Mapping[str, Any], *, mention_universe: Sequence[str], phase: str) -> Dict[str, Any]:
    """The seat signal of one seat result: its pre-parsed `signal`, else `parse_seat_signal` of its fields."""
    sig = item.get("signal")
    if isinstance(sig, dict):
        return sig
    return parse_seat_signal(
        str(item.get("text") or ""),
        handle=str(item.get("handle") or ""),
        enabled_handles=mention_universe,
        mode=phase,
        ok=bool(item.get("ok", True)),
        error=str(item.get("error") or ""),
        seat_status=str(item.get("status") or ""),
        timed_out=bool(item.get("timed_out", False)),
        user_stopped=bool(item.get("user_stopped", False)),
        failure_class=str(item.get("failure_class") or ""),
        reset_at=item.get("reset_at"),
    )


def explicit_stop_decision(*, shutting_down: bool, locale: Optional[str] = None) -> Dict[str, str]:
    """Terminal `stop_andon` for an explicit stop.

    `shutdown` when the orchestrator is closing or draining (the session can be resumed after the
    restart), otherwise `user_stop` (a Stop or room deletion requested by the user).
    """
    if shutting_down:
        return {"action": "stop_andon", "reason_code": "shutdown",
                "reason_text": t("autopilot.stop.shutdown", locale)}
    return {"action": "stop_andon", "reason_code": "user_stop", "reason_text": t("autopilot.stop.user", locale)}


def _collect_handoff_targets(
    signals: Dict[str, Dict[str, Any]],
    *,
    mention_universe: Sequence[str],
    participants: Sequence[str],
    prev_done: Set[str],
    inflight: Set[str],
) -> List[str]:
    """Peers that a seat's `to=` explicitly asks into the next wave, in first-mention order."""
    targets: List[str] = []
    for h, s in signals.items():
        st = s["status"]
        for tgt in s.get("to") or []:
            # A pre-parsed signal may still name a seat parked after the wave started.
            if tgt not in mention_universe or tgt in targets:
                continue
            if st == "handoff":
                targets.append(tgt)
            elif st == "done" and s.get("explicit") and h != tgt:
                # Completion credits the sender. It proves nothing about which later or concurrent
                # results the recipient saw. The coordinator removes receipt echoes before planning.
                targets.append(tgt)
            elif st == "continue" and s.get("explicit"):
                # `status=continue to=@peer` keeps the sender working AND asks a peer back in: one parked
                # before this round (earlier `done`/`handoff`) or outside the current participants. A peer in
                # flight or answering in this same wave has not seen the request yet, so it is left alone and
                # the sender re-asks after reading its reply; a habitual `to=` thus wakes a peer at most every
                # other wave, and the handoff stagnation grace (2) bounds the loop.
                if (
                    tgt != h
                    and tgt not in signals
                    and tgt not in inflight
                    and (tgt in prev_done or tgt not in participants)
                ):
                    targets.append(tgt)
    return targets


@dataclass(frozen=True)
class _Round:
    """Snapshot of a batch before updating quorum or scheduling a wave."""

    consensus: bool
    number: int
    cap: int
    phase: str
    locale: Optional[str]
    results: Sequence[Dict[str, Any]]
    signals: Dict[str, Dict[str, Any]]
    participants: Sequence[str]
    available: Sequence[str]
    done: Set[str]
    streak: int
    stance: str
    inflight: Set[str]
    busy: str
    wakes: List[str]
    sync_peers: List[str]
    late: List[str]
    pending_discuss: bool
    dissent: bool
    history: Sequence[str]

    @property
    def cap_label(self) -> str:
        return round_cap_label(self.cap)


@dataclass(frozen=True)
class _Routing:
    """A quorum snapshot with eligible targets partitioned by immediate availability."""

    done: Set[str]
    newly_done: bool
    active: List[str]
    idle: List[str]
    idle_sync: List[str]
    handoffs: List[str]
    ready: List[str]
    deferred: List[str]
    continuing: List[str]
    discuss: bool
    failed: bool
    stance: str


def _seats(handles: Sequence[str]) -> str:
    return ", ".join(f"@{h}" for h in handles)


def _human_pause(questions: Sequence[Tuple[str, str]], locale: Optional[str]) -> str:
    """Budget the combined note so a very long question cannot displace another seat's decision."""
    labels = [f"@{seat}" for seat, _ in questions]
    empty = t("autopilot.stop.need_human", locale, detail="")
    room = MAX_EVENT_CHARS - len(empty) - sum(len(label) + 4 for label in labels)
    reasons = [redact_text(why) if why != "human_question_detected" else "" for _, why in questions]
    if sum(map(len, reasons)) > room:
        reasons = [keep_ends(why, room // len(questions)) for why in reasons]
    detail = "; ".join(label + (f": {why}" if why else "") for label, why in zip(labels, reasons))
    return t("autopilot.stop.need_human", locale, detail=detail)


def legacy_pause_display(reply: Mapping[str, Any], note: Mapping[str, Any]) -> Optional[str]:
    """Recover a clipped legacy note for display only when the adjacent reply proves the exact match."""
    meta = note["metadata"]
    if (note["kind"] != "system_note" or meta.get("autopilot") is not True
            or meta.get("autopilot_event") != "stop_andon"
            or meta.get("reason_code") != "need_human" or reply["kind"] not in ("proposal", "critique")
            or reply["room_id"] != note["room_id"] or reply["seq"] >= note["seq"]):
        return None
    signal = reply["metadata"].get("autopilot")
    if (not isinstance(signal, dict) or signal.get("explicit") is not True or signal.get("status") != "need_human"
            or not signal.get("round") or signal["round"] != meta.get("round")):
        return None
    prefix = signal.get("reason")
    if not isinstance(prefix, str) or len(prefix) != 240:
        return None
    footer = _TRAILING_STATUS_TAG_RE.fullmatch(reply["content"].rstrip().rpartition("\n")[2])
    fields = status_fields(footer.group()) if footer else {}
    full = fields.get("reason", "")
    if (fields.get("status") != "need_human" or full == prefix or not full.startswith(prefix)
            or "[truncated " in full):
        return None
    seat = reply["author_seat"]
    for locale in SUPPORTED_LOCALES:
        if _human_pause([(seat, prefix)], locale) == note["content"]:
            return _human_pause([(seat, full)], locale)
    return None


def _stop(r: _Round, *, reason_code: str, text: str, done: Set[str]) -> RoundDecision:
    return {
        "action": "stop_andon", "next_targets": [], "next_mode": "chat",
        "reason_code": reason_code, "reason_text": text, "done_seats": set(done),
        "no_progress_streak": r.streak, "stance_key": r.stance, "pending_wakes": [],
    }


def _check_signals(r: _Round, failed: List[str], timeouts: List[str], allow_partial_retry: bool) -> Optional[RoundDecision]:
    """Stop and failure precedence before any quorum credit is awarded."""
    if any(s["status"] == "cancelled" for s in r.signals.values()):
        return _stop(r, reason_code="user_stop", text=t("autopilot.stop.user", r.locale), done=r.done - r.inflight)
    limited = {h: s.get("reset_at") for h, s in r.signals.items() if s["status"] == "usage_limit"}
    if limited:
        return usage_limit_stop_decision(limited, done_seats=r.done - r.inflight,
                                         no_progress_streak=r.streak, stance_key=r.stance, locale=r.locale)
    # A missing prompt acknowledgement can leave a mutation in doubt. A successful
    # peer cannot make a new wave safe. The coordinator drains any peers still running.
    blocked = [str(item["handle"]) for item in r.results if item.get("pause_autopilot")]
    if blocked:
        timeout = any(h in timeouts for h in blocked)
        return _stop(r, reason_code="seat_timeout" if timeout else "seat_error",
                     text=t("autopilot.stop.timeout" if timeout else "autopilot.stop.error", r.locale,
                            seats=_seats(blocked)), done=r.done - r.inflight - set(blocked))
    if failed and len(failed) == len(r.results):
        if r.inflight:
            return {
                "action": "wait_inflight", "next_targets": [], "next_mode": "chat",
                "reason_code": "waiting_inflight", "reason_text": t("autopilot.waiting_inflight", r.locale, busy=r.busy),
                "done_seats": r.done - set(failed) - r.inflight, "no_progress_streak": r.streak,
                "stance_key": r.stance, "pending_wakes": r.wakes, "pending_discuss": r.pending_discuss,
            }
        if not allow_partial_retry:
            if timeouts:
                failure = _stop(r, reason_code="seat_timeout", done=r.done,
                                text=t("autopilot.stop.timeout", r.locale, seats=_seats(timeouts)))
            else:
                failure = _stop(r, reason_code="seat_error", done=r.done,
                                text=t("autopilot.stop.error", r.locale, seats=_seats(failed)))
            failure["pending_discuss"] = False
            return failure

    questions = [(h, s.get("reason") or "") for h, s in r.signals.items() if s["status"] == "need_human"]
    if questions:
        return _stop(r, reason_code="need_human", done=r.done - r.inflight,
                     text=_human_pause(questions, r.locale))
    return None


def _route(r: _Round, failed: bool) -> _Routing:
    """Credit completed senders, wake actionable peers, and expand the active set only on a request."""
    done = r.done - r.inflight
    for h, sig in r.signals.items():
        if sig["status"] in ("done", "handoff"):
            done.add(h)
        elif sig["status"] in ("continue", "discuss", "error", "timeout"):
            done.discard(h)
    handoffs = _collect_handoff_targets(
        r.signals, mention_universe=r.available, participants=r.participants,
        prev_done=r.done, inflight=r.inflight,
    )
    # Announce fresh handoffs first, but keep already deferred wakes ahead of new ones.
    ready = [h for h in dict.fromkeys(handoffs + r.wakes) if h not in r.inflight]
    deferred = [h for h in dict.fromkeys(r.wakes + handoffs) if h in r.inflight]
    continuing = [h for h, s in r.signals.items() if s["status"] == "continue"]
    discussion = [s for s in r.signals.values() if s["status"] == "discuss"]
    discuss = bool(r.dissent or discussion or r.pending_discuss)
    if discuss:
        done.clear()
    else:
        done.difference_update(ready)

    # Handoffs alone never reset stagnation. The number of genuinely finished seats must grow.
    newly_done = len(done) > len(r.done) and any(
        r.signals.get(h, {}).get("status") == "done" for h in done - r.done
    )
    active = [h for h in r.participants if h]
    for tgt in handoffs + r.wakes + r.sync_peers:
        if tgt not in active and tgt in r.available:
            active.append(tgt)
    if discussion:
        for sig in discussion:
            for tgt in sig.get("to") or []:
                if tgt not in active and tgt in r.available:
                    active.append(tgt)
        if len(active) < 2 and len(r.available) >= 2:
            active.extend(h for h in r.available if h not in active)
    stance = "|".join(
        f"{h}:{r.signals[h]['status']}:{','.join(r.signals[h].get('to') or [])}" for h in sorted(r.signals)
    ) + f"|dissent={int(r.dissent)}"
    return _Routing(
        done=done, newly_done=newly_done, active=active, idle=[h for h in active if h not in r.inflight],
        idle_sync=[h for h in r.sync_peers if h not in r.inflight],
        handoffs=handoffs, ready=ready, deferred=deferred, continuing=continuing, discuss=discuss,
        failed=failed, stance=stance,
    )


def _wait(r: _Round, route: _Routing, *, discuss: bool = False, streak: Optional[int] = None) -> RoundDecision:
    keep_discuss = discuss or r.pending_discuss
    return {
        "action": "wait_inflight", "next_targets": [],
        "next_mode": "discuss" if r.consensus or keep_discuss else "chat",
        "reason_code": "waiting_inflight", "reason_text": t("autopilot.waiting_inflight", r.locale, busy=r.busy),
        "done_seats": set(route.done), "no_progress_streak": r.streak if streak is None else streak,
        "stance_key": r.stance if streak is None else route.stance,
        "pending_wakes": list(dict.fromkeys(route.deferred + (route.active if discuss else route.ready))),
        "pending_discuss": keep_discuss,
    }


def _quorum_or_wait(r: _Round, route: _Routing) -> Optional[RoundDecision]:
    """Never close with peers or wakes outstanding. Waiting takes precedence over cap and stagnation."""
    peers_compared = r.number >= 2 or r.phase == "discuss"
    if not r.inflight:
        if route.deferred or route.ready or r.sync_peers or route.discuss or route.failed:
            return None
        if not all(h in route.done for h in route.active):
            return None
        if r.consensus:
            # Parallel seats have not read each other's first chat replies yet.
            if len(route.active) >= 2 and not peers_compared:
                return None
            reason_code = "quorum_consensus"
            reason_text = t("autopilot.done.consensus", r.locale, rounds=r.number)
        else:
            if route.continuing:
                return None
            reason_code = "quorum_done"
            reason_text = t("autopilot.done.complete", r.locale, rounds=r.number)
        return {
            "action": "stop_done", "next_targets": [], "next_mode": "discuss" if r.consensus else "chat",
            "reason_code": reason_code, "reason_text": reason_text, "done_seats": route.done,
            "no_progress_streak": 0, "stance_key": "", "pending_wakes": [],
        }
    if r.consensus:
        idle_converged = (peers_compared and not route.discuss and not route.ready and not route.continuing
                          and not route.failed and all(h in route.done for h in route.idle))
        if len(route.idle) < 2 or idle_converged:
            return _wait(r, route)
    elif route.discuss:
        if len(route.idle) < 2:
            return _wait(r, route, discuss=True)
    elif not route.ready and not route.continuing:
        return _wait(r, route)
    return None


def _rolling_text(r: _Round, targets: List[str]) -> str:
    return t("autopilot.next.rolling", r.locale, round=r.number + 1, max_rounds=r.cap_label,
             seats=_seats(targets), busy=r.busy)


def _late_text(r: _Round, targets: List[str], sources: List[str]) -> str:
    return t("autopilot.next.late_sync", r.locale, round=r.number + 1, max_rounds=r.cap_label,
             from_seats=_seats(sources) or "@peer", seats=_seats(targets))


def _consensus(r: _Round, route: _Routing) -> RoundDecision:
    late_sync = bool((r.late or r.sync_peers) and not r.inflight)
    signature = _build_progress_signature(r.signals, r.results)[0] if r.cap == UNLIMITED_AUTO_MAX_ROUNDS else ""
    repeated = route.stance == r.stance or bool(signature and signature in r.history)
    streak = r.streak + 1 if r.number >= 2 and repeated and not late_sync else 0
    if streak >= 2:
        if r.inflight:
            return _wait(r, route, streak=streak)
        return {
            "action": "stop_andon", "next_targets": [], "next_mode": "discuss", "reason_code": "stagnation",
            "reason_text": t("autopilot.stop.stagnation_discuss", r.locale), "done_seats": route.done,
            "no_progress_streak": streak, "stance_key": route.stance, "pending_wakes": [],
        }
    if r.inflight:
        reason_code = "rolling_discuss"
        reason_text = _rolling_text(r, route.idle)
    elif late_sync and r.late:
        reason_code = "late_result_sync"
        reason_text = _late_text(r, route.idle, r.late)
    else:
        reason_code = "consensus_round"
        reason_text = t("autopilot.next.discuss", r.locale, round=r.number + 1, max_rounds=r.cap_label)
    return {
        "action": "continue_discuss", "next_targets": route.idle, "next_mode": "discuss",
        "reason_code": reason_code, "reason_text": reason_text, "done_seats": set() if late_sync else route.done,
        "no_progress_streak": streak, "stance_key": route.stance,
        "pending_wakes": route.deferred, "progress_sig": signature,
    }


@dataclass(frozen=True)
class _NextWork:
    action: Literal["continue_discuss", "continue_work"]
    mode: _Mode
    targets: List[str]
    done: Set[str]
    reason_code: str
    reason_text: str


def _next_work(r: _Round, route: _Routing) -> Optional[_NextWork]:
    """Resolve the next complete-mode wave before assessing its progress."""
    if route.discuss:
        if r.inflight:
            reason_code = "rolling_discuss"
            reason_text = _rolling_text(r, route.idle)
        else:
            reason_code = "blocker_discuss"
            reason_text = t("autopilot.next.blocker_discuss", r.locale, round=r.number + 1, max_rounds=r.cap_label)
        return _NextWork("continue_discuss", "discuss", route.idle, route.done, reason_code, reason_text)
    if route.ready:
        targets = [h for h in route.idle if h in route.ready or h in route.continuing or h in route.idle_sync]
        if r.inflight:
            reason_code = "rolling_handoff"
            reason_text = _rolling_text(r, targets)
        else:
            reason_code = "peer_handoff"
            reason_text = t("autopilot.next.handoff", r.locale, round=r.number + 1,
                            max_rounds=r.cap_label, seats=_seats(route.ready))
        return _NextWork("continue_discuss", "chat", targets, route.done - set(targets), reason_code, reason_text)
    if route.idle_sync and not r.inflight:
        targets = [h for h in route.active if h in route.idle_sync or h not in route.done]
        sources = r.late or [h for h in route.active if h not in route.idle_sync]
        return _NextWork("continue_work", "chat", targets, route.done - set(route.idle_sync),
                         reason_code="late_result_sync", reason_text=_late_text(r, targets, sources))

    targets = [h for h in route.idle if h not in route.done]
    if not targets:
        if r.inflight:
            return None
        targets = route.active
    if r.inflight:
        reason_code = "rolling_work"
        reason_text = _rolling_text(r, targets)
    else:
        reason_code = "work_remaining"
        reason_text = t("autopilot.next.work", r.locale, round=r.number + 1,
                        max_rounds=r.cap_label, seats=_seats(targets))
    return _NextWork("continue_work", "chat", targets, route.done, reason_code, reason_text)


def _complete(r: _Round, route: _Routing, *, changed: bool, work_changed: bool, scan_capped: bool,
              prev_sig: str) -> RoundDecision:
    work = _next_work(r, route)
    if work is None:
        return _wait(r, route)
    signature, substantive = _build_progress_signature(r.signals, r.results)
    # A committed outcome can have the same reason as the preceding bare acknowledgement.
    # Keep a single evidence bit: counters and successive revision IDs cannot buy more turns.
    if work_changed:
        signature = "work|" + signature
    repeated = bool(signature and (signature == prev_sig or signature in r.history))
    progress = (
        changed or bool(r.late or route.idle_sync)
        or (work_changed and not repeated)
        or (route.newly_done and (r.cap != UNLIMITED_AUTO_MAX_ROUNDS or not repeated))
        or (r.phase != work.mode and not repeated)
    )
    streak = 0 if progress else r.streak + 1
    # Only new, substantive prose earns extra grace. A handoff loop never earns it.
    limit = 2 if repeated or not substantive or route.handoffs else (4 if scan_capped else 3)
    if streak >= limit:
        if r.inflight:
            return _wait(r, route, streak=streak)
        key = "autopilot.stop.stagnation_work_truncated" if scan_capped else "autopilot.stop.stagnation_work"
        return {
            "action": "stop_andon", "next_targets": [], "next_mode": "chat",
            "reason_code": "stagnation", "reason_text": t(key, r.locale), "done_seats": work.done,
            "no_progress_streak": streak, "stance_key": route.stance, "progress_sig": signature,
            "workspace_scan_capped": scan_capped, "pending_wakes": [],
        }
    return {
        "action": work.action, "next_targets": work.targets, "next_mode": work.mode,
        "reason_code": work.reason_code, "reason_text": work.reason_text, "done_seats": work.done,
        "no_progress_streak": streak, "stance_key": route.stance, "progress_sig": signature,
        "workspace_scan_capped": scan_capped, "pending_wakes": route.deferred, "pending_discuss": False,
    }


def evaluate_autopilot_round(
    *,
    auto_mode: str,
    round_num: int,
    max_rounds: int,
    results: Sequence[Dict[str, Any]],
    enabled_handles: Sequence[str],
    room_enabled_handles: Optional[Sequence[str]] = None,
    done_seats: Set[str],
    dissent: Optional[Dict[str, Any]],
    workspace_changed: bool,
    no_progress_streak: int,
    prev_stance_key: str = "",
    phase: str = "chat",
    user_cancelled: bool = False,
    shutting_down: bool = False,
    locale: Optional[str] = None,
    workspace_scan_capped: bool = False,
    artifact_changed: bool = False,
    work_changed: bool = False,
    prev_progress_sig: str = "",
    seen_progress_sigs: Optional[Sequence[str]] = None,
    in_flight_handles: Optional[Sequence[str]] = None,
    pending_wakes: Optional[Sequence[str]] = None,
    late_result_handles: Optional[Sequence[str]] = None,
    pending_sync_peers: Optional[Sequence[str]] = None,
    pending_discuss: bool = False,
    allow_partial_failure_retry: bool = False,
) -> RoundDecision:
    """Decide in order: explicit stops, provider outcomes, quorum/peers, cap, then progress."""
    mode = normalize_auto_mode(auto_mode)
    if mode == "off":
        return {
            "action": "stop_done", "next_targets": [], "next_mode": "chat",
            "reason_code": "auto_off", "reason_text": "", "done_seats": set(done_seats),
            "no_progress_streak": 0, "stance_key": "", "pending_wakes": [], "pending_discuss": False,
        }
    if user_cancelled:
        stop = explicit_stop_decision(shutting_down=shutting_down, locale=locale)
        return {
            "action": "stop_andon", "next_targets": [], "next_mode": "chat",
            "reason_code": stop["reason_code"], "reason_text": stop["reason_text"], "done_seats": set(done_seats),
            "no_progress_streak": no_progress_streak, "stance_key": prev_stance_key,
            "pending_wakes": [], "pending_discuss": False,
        }

    available = room_enabled_handles if room_enabled_handles is not None else enabled_handles
    signals = {
        str(item.get("handle") or ""): result_signal(item, mention_universe=available, phase=phase)
        for item in results
    }
    inflight = [h for h in dict.fromkeys(in_flight_handles or ()) if h and h not in signals]
    timeouts = [h for h, s in signals.items() if s["status"] == "timeout"]
    failed = [h for h, s in signals.items() if s["status"] == "error"] + timeouts
    # Explicit structured signals take precedence over heuristic keyword dissent.
    explicit = bool(signals) and all(s.get("explicit") for s in signals.values())
    r = _Round(
        consensus=mode == "consensus", number=round_num, cap=max_rounds, phase=phase, locale=locale,
        results=results, signals=signals, participants=enabled_handles, available=available,
        done=done_seats, streak=no_progress_streak, stance=prev_stance_key,
        inflight=set(inflight), busy=_seats(inflight),
        wakes=[h for h in dict.fromkeys(pending_wakes or ()) if h and h in available],
        sync_peers=[h for h in dict.fromkeys(pending_sync_peers or ()) if h and h in available],
        late=[h for h in dict.fromkeys(late_result_handles or ()) if h],
        pending_discuss=pending_discuss,
        dissent=bool((dissent or {}).get("detected") and not explicit and not failed),
        history=seen_progress_sigs or (),
    )
    early = _check_signals(r, failed, timeouts, allow_partial_failure_retry)
    if early is not None:
        return early
    route = _route(r, bool(failed))
    settled = _quorum_or_wait(r, route)
    if settled is not None:
        return settled
    if round_cap_reached(round_num, max_rounds):
        stop_at_cap = _stop(r, reason_code="max_rounds", done=route.done,
                            text=t("autopilot.stop.max_rounds", locale, max_rounds=r.cap_label))
        stop_at_cap["pending_wakes"] = route.deferred
        stop_at_cap["pending_discuss"] = False
        return stop_at_cap
    if r.consensus:
        return _consensus(r, route)
    return _complete(r, route, changed=workspace_changed or artifact_changed, work_changed=work_changed,
                     scan_capped=workspace_scan_capped, prev_sig=prev_progress_sig)


def _safe_num(val: Any) -> float:
    try:
        num = float(val or 0)
        return num if num > 0 else 0.0
    except (TypeError, ValueError):
        logger.debug("non-numeric autopilot metric; using 0", exc_info=True)
        return 0.0


def should_auto_compact(
    provider: Union[str, Capabilities],
    last_usage: Optional[Dict[str, Any]],
    *,
    last_projected_seq: int = 0,
    window_tokens: Optional[int] = None,
    window_pct_threshold: float = DEFAULT_COMPACT_WINDOW_PCT,
    active_tokens_threshold: int = DEFAULT_COMPACT_ACTIVE_TOKENS,
    total_delta_threshold: int = DEFAULT_COMPACT_TOTAL_DELTA,
    cache_delta_threshold: int = DEFAULT_COMPACT_CACHE_DELTA,
    cooldown_seconds: float = DEFAULT_COMPACT_COOLDOWN_S,
    now: Optional[float] = None,
) -> Tuple[bool, str]:
    """Decide whether a `native_compact` seat (its `Capabilities` or a default instance id) auto-compacts pre-turn."""
    caps = provider if isinstance(provider, Capabilities) else default_capabilities(str(provider or ""))
    if caps is None or not caps.native_compact:
        return False, ""
    if not isinstance(last_usage, dict) or not last_usage:
        return False, ""
    ts = time.time() if now is None else float(now)
    baseline = last_usage.get("compact_baseline") if isinstance(last_usage.get("compact_baseline"), dict) else None
    failed_at = _safe_num(last_usage.get("compact_failed_at"))

    last_obj = last_usage.get("last") if isinstance(last_usage.get("last"), dict) else None
    ctx_win = _safe_num(last_usage.get("modelContextWindow") or last_usage.get("context_window"))
    # Some legacy ACP records copied cumulative input into last.inputTokens.
    last_tok = _safe_num(last_obj.get("totalTokens") if last_obj else None)
    if last_obj and "totalTokens" not in last_obj and not caps.active_context_compaction:
        last_tok = _safe_num(last_obj.get("inputTokens"))

    # A requested window can reduce the budget, but cannot enlarge a reported one.
    if ctx_win > 0 and window_tokens and window_tokens > 0:
        ctx_win = min(ctx_win, window_tokens)

    # Anti-loop cooldown after either a successful compaction or a failed compaction attempt (P0-2 & P0-3).
    last_attempt_at = max(_safe_num(baseline.get("compacted_at")) if baseline else 0.0, failed_at)
    if last_attempt_at > 0:
        elapsed = max(0.0, ts - last_attempt_at)
        if elapsed < cooldown_seconds:
            is_window_emergency = bool(
                failed_at < last_attempt_at  # only allow emergency retry after a prior success, not repeated failure
                and ctx_win > 0
                and last_tok > 0
                and (last_tok / ctx_win) * 100.0 >= DEFAULT_COMPACT_EMERGENCY_PCT
                and elapsed >= DEFAULT_COMPACT_EMERGENCY_COOLDOWN_S
            )
            if not is_window_emergency:
                return False, ""

    # 1. Exact context window providers (Codex app-server & Antigravity ACP `usage_update`): never fall through to cumulative counters (P2-11).
    if ctx_win > 0:
        if last_tok > 0:
            pct = (last_tok / ctx_win) * 100.0
            if last_tok * 100 >= float(window_pct_threshold) * ctx_win:
                return True, f"{round(pct)}% ({round(last_tok / 1000)}k/{round(ctx_win / 1000)}k)"
            if active_tokens_threshold > 0 and last_tok >= float(active_tokens_threshold):
                return True, f"{round(last_tok / 1000)}k ctx"
        return False, ""

    # 2. Cumulative session token counters (a native-compaction seat whose usage reports no context window)
    # A per-turn estimate may trigger compaction, but never suppress the cumulative safeguards.
    if caps.active_context_compaction:
        last_turn_in = _safe_num(last_usage.get("last_turn_input_tokens"))
        if (window_tokens and window_tokens > 0 and last_turn_in * 100 >= window_pct_threshold * window_tokens
                or active_tokens_threshold > 0 and last_turn_in >= active_tokens_threshold):
            return True, f"{round(last_turn_in / 1000)}k/turn"
    total_tok = _safe_num(last_usage.get("total_tokens") or last_usage.get("totalTokens"))
    cache_tok = _safe_num(last_usage.get("cache_read_tokens"))
    base_total = _safe_num(baseline.get("total_tokens")) if baseline else 0.0
    base_cache = _safe_num(baseline.get("cache_read_tokens")) if baseline else 0.0
    delta_total = total_tok - base_total if total_tok >= base_total else total_tok
    delta_cache = cache_tok - base_cache if cache_tok >= base_cache else cache_tok
    if delta_total >= float(total_delta_threshold):
        return True, f"Δ{delta_total / 1_000_000:.1f}M tok"
    if delta_cache >= float(cache_delta_threshold):
        return True, f"Δ{delta_cache / 1_000_000:.1f}M cache"
    return False, ""


def with_compact_baseline(
    prev_usage: Optional[Dict[str, Any]],
    new_usage: Optional[Dict[str, Any]] = None,
    *,
    seq: int = 0,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Build updated `last_usage` recording a fresh post-compaction baseline after SUCCESSFUL compaction."""
    ts = time.time() if now is None else float(now)
    prev = dict(prev_usage) if isinstance(prev_usage, dict) else {}
    nxt = dict(new_usage) if isinstance(new_usage, dict) else {}

    merged: Dict[str, Any] = {**prev, **nxt}
    merged.pop("compact_failed_at", None)
    merged.pop("last_turn_input_tokens", None)
    prev_total = _safe_num(prev.get("total_tokens") or prev.get("totalTokens"))
    new_total = _safe_num(nxt.get("total_tokens") or nxt.get("totalTokens"))
    eff_total = max(prev_total, new_total)
    if eff_total > 0:
        merged["total_tokens"] = int(eff_total)

    prev_cache = _safe_num(prev.get("cache_read_tokens"))
    new_cache = _safe_num(nxt.get("cache_read_tokens"))
    eff_cache = max(prev_cache, new_cache)
    if eff_cache > 0:
        merged["cache_read_tokens"] = int(eff_cache)

    ctx_win = _safe_num(merged.get("modelContextWindow") or merged.get("context_window"))
    # Clear pre-compaction per-turn fields reported by the `/compact` summarization turn itself
    # (e.g. `agy acp /compact` emits `usage_update` with the pre-compaction prompt size!).
    for stale_k in ("used", "totalTokens", "inputTokens", "outputTokens", "cachedReadTokens", "thoughtTokens"):
        merged.pop(stale_k, None)
    if ctx_win > 0:
        merged["last"] = {"totalTokens": 0, "inputTokens": 0, "compacted": True}

    merged["compact_baseline"] = {
        "total_tokens": int(eff_total),
        "cache_read_tokens": int(eff_cache),
        "compacted_at": ts,
        "seq": int(seq or 0),
    }
    return merged


def with_compact_failure_cooldown(
    prev_usage: Optional[Dict[str, Any]],
    *,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Record ONLY a retry cooldown timestamp on failed auto-compact without faking compaction success (P0-3)."""
    ts = time.time() if now is None else float(now)
    merged = dict(prev_usage) if isinstance(prev_usage, dict) else {}
    merged["compact_failed_at"] = ts
    return merged


def preserve_compact_baseline(
    prev_usage: Optional[Dict[str, Any]],
    new_usage: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Carry forward existing `compact_baseline` / `compact_failed_at` across normal turns."""
    nxt = dict(new_usage) if isinstance(new_usage, dict) else {}
    if not isinstance(prev_usage, dict):
        return nxt
    prev_base = prev_usage.get("compact_baseline")
    if isinstance(prev_base, dict) and "compact_baseline" not in nxt:
        nxt["compact_baseline"] = dict(prev_base)
    if "compact_failed_at" in prev_usage and "compact_failed_at" not in nxt:
        nxt["compact_failed_at"] = prev_usage["compact_failed_at"]
    return nxt
