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
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union

from concile.db_schema import (
    UNLIMITED_AUTO_MAX_ROUNDS,
    VALID_AUTO_MODES,
    clamp_auto_max_rounds as clamp_auto_max_rounds,
)
from concile.i18n import t
from concile.orchestrator_common import _MENTION_RE
from concile.log import get_logger
from concile.providers.base import Capabilities
from concile.providers.drivers import default_capabilities

logger = get_logger(__name__)

DEFAULT_ROLLING_GRACE_S = 3.0

DEFAULT_COMPACT_WINDOW_PCT = 75.0
DEFAULT_COMPACT_EMERGENCY_PCT = 90.0
DEFAULT_COMPACT_EMERGENCY_COOLDOWN_S = 60.0
DEFAULT_COMPACT_ACTIVE_TOKENS = 200_000
DEFAULT_COMPACT_TOTAL_DELTA = 3_500_000
DEFAULT_COMPACT_CACHE_DELTA = 45_000_000
DEFAULT_COMPACT_COOLDOWN_S = 300.0

_STATUS_TAG_RE = re.compile(
    r"`?\[CONCILE_STATUS\s+([^\]]+)\]`?",
    re.IGNORECASE,
)
_TRAILING_STATUS_TAG_RE = re.compile(
    r"\s*`?\[CONCILE_STATUS\s+[^\]]+\]`?\s*$",
    re.IGNORECASE,
)
_KV_RE = re.compile(
    r'([a-z_]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s\]]+))',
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
            "use `status=need_human` ONLY if a human decision is strictly required."
        )
    notes: List[str] = []
    busy_list = [h for h in dict.fromkeys(in_flight_handles or ()) if h]
    if busy_list:
        busy_txt = ", ".join(f"@{h}" for h in busy_list)
        notes.append(
            f"Note: {busy_txt} is still working in the background — continue independently without duplicating its work "
            "or waiting on it; its result will be fed in automatically once finished."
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

    raw_text = str(text or "")
    matches = list(_STATUS_TAG_RE.finditer(raw_text))
    if matches:
        body = matches[-1].group(1)
        fields: Dict[str, str] = {}
        for km in _KV_RE.finditer(body):
            key = km.group(1).lower()
            val = km.group(2) if km.group(2) is not None else (km.group(3) if km.group(3) is not None else (km.group(4) or ""))
            fields[key] = val.strip()
        raw_status = fields.get("status", "").lower()
        norm_status = _STATUS_ALIASES.get(raw_status, "")
        if norm_status:
            targets = _resolve_peer_handles(fields.get("to", ""), enabled_handles, handle)
            if norm_status == "handoff" and not targets:
                norm_status = "discuss"
            return {
                "status": norm_status,
                "to": targets,
                "reason": fields.get("reason", "")[:240],
                "explicit": True,
            }

    # Deterministic heuristic fallback when a provider omits the machine footer.
    tail = raw_text[-1400:]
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
        ev = item.get("event") if isinstance(item.get("event"), dict) else {}
        meta = ev.get("metadata") if isinstance(ev.get("metadata"), dict) else {}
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


def usage_limit_stop_decision(limited: Mapping[str, Optional[float]], *, done_seats: Set[str],
                              no_progress_streak: int, stance_key: str, locale: Optional[str]) -> Dict[str, Any]:
    """Resumable `usage_limit` stop: no seat that is not usage-limited (`limited`: handle -> reset time) is left
    with work. The coordinator parks a limited seat while others can go on (`autopilot.seat_parked`)."""
    return {
        "action": "stop_andon",
        "next_targets": [],
        "next_mode": "chat",
        "reason_code": "usage_limit",
        **_usage_limit_text(limited, locale, "autopilot.stop.usage_limit"),
        "done_seats": set(done_seats),
        "no_progress_streak": no_progress_streak,
        "stance_key": stance_key,
        "pending_wakes": [],
    }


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
    updated_done: Set[str],
    inflight: Set[str],
) -> List[str]:
    """Peers that a seat's `to=` explicitly asks into the next wave, in first-mention order."""
    targets: List[str] = []
    for h, s in signals.items():
        st = s["status"]
        for tgt in s.get("to") or []:
            if tgt in targets:
                continue
            if st == "handoff":
                targets.append(tgt)
            elif st == "done" and s.get("explicit"):
                # `status=done to=@peer` addressing an enabled peer who has not yet completed is a handoff
                # instead of silently dropping `to=`.
                if tgt in mention_universe and tgt not in updated_done:
                    targets.append(tgt)
            elif st == "continue" and s.get("explicit"):
                # `status=continue to=@peer` keeps the sender working AND asks a peer back in: one parked
                # before this round (earlier `done`/`handoff`) or outside the current participants. A peer in
                # flight or answering in this same wave has not seen the request yet, so it is left alone and
                # the sender re-asks after reading its reply; a habitual `to=` thus wakes a peer at most every
                # other wave, and the handoff stagnation grace (2) bounds the loop.
                if (
                    tgt != h
                    and tgt in mention_universe
                    and tgt not in signals
                    and tgt not in inflight
                    and (tgt in prev_done or tgt not in participants)
                ):
                    targets.append(tgt)
    return targets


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
    prev_progress_sig: str = "",
    seen_progress_sigs: Optional[Sequence[str]] = None,
    in_flight_handles: Optional[Sequence[str]] = None,
    pending_wakes: Optional[Sequence[str]] = None,
    late_result_handles: Optional[Sequence[str]] = None,
    pending_sync_peers: Optional[Sequence[str]] = None,
    pending_discuss: bool = False,
    allow_partial_failure_retry: bool = False,
) -> Dict[str, Any]:
    """Deterministically decide whether Autopilot stops (Quorum/Andon), waits on in-flight peers, or runs the next wave."""
    clean_mode, cap_txt = normalize_auto_mode(auto_mode), round_cap_label(max_rounds)
    if clean_mode == "off":
        return {
            "action": "stop_done",
            "next_targets": [],
            "next_mode": "chat",
            "reason_code": "auto_off",
            "reason_text": "",
            "done_seats": set(done_seats),
            "no_progress_streak": 0,
            "stance_key": "",
            "pending_wakes": [],
            "pending_discuss": False,
        }

    if user_cancelled:
        return {
            **explicit_stop_decision(shutting_down=shutting_down, locale=locale),
            "next_targets": [],
            "next_mode": "chat",
            "done_seats": set(done_seats),
            "no_progress_streak": no_progress_streak,
            "stance_key": prev_stance_key,
            "pending_wakes": [],
            "pending_discuss": False,
        }

    mention_universe = list(room_enabled_handles) if room_enabled_handles is not None else list(enabled_handles)
    signals: Dict[str, Dict[str, Any]] = {
        str(item.get("handle") or ""): result_signal(item, mention_universe=mention_universe, phase=phase)
        for item in results
    }

    inflight_list: List[str] = [h for h in dict.fromkeys(in_flight_handles or ()) if h and h not in signals]
    inflight_set: Set[str] = set(inflight_list)
    busy_str = ", ".join(f"@{h}" for h in inflight_list)
    late_list: List[str] = [h for h in dict.fromkeys(late_result_handles or ()) if h]
    incoming_wakes: List[str] = [h for h in dict.fromkeys(pending_wakes or ()) if h and h in mention_universe]
    sync_peers_all: List[str] = [h for h in dict.fromkeys(pending_sync_peers or ()) if h and h in mention_universe]

    # Only a genuine user Stop (global or per-seat) halts with `user_stop`; timeouts are handled separately.
    if any(s["status"] == "cancelled" for s in signals.values()):
        return {
            "action": "stop_andon",
            "next_targets": [],
            "next_mode": "chat",
            "reason_code": "user_stop",
            "reason_text": t("autopilot.stop.user", locale),
            "done_seats": set(done_seats) - inflight_set,
            "no_progress_streak": no_progress_streak,
            "stance_key": prev_stance_key,
            "pending_wakes": [],
        }

    usage_limited = {h: s.get("reset_at") for h, s in signals.items() if s["status"] == "usage_limit"}
    if usage_limited:
        return usage_limit_stop_decision(usage_limited, done_seats=set(done_seats) - inflight_set,
                                         no_progress_streak=no_progress_streak, stance_key=prev_stance_key,
                                         locale=locale)

    errored = [h for h, s in signals.items() if s["status"] == "error"]
    timed_out_seats = [h for h, s in signals.items() if s["status"] == "timeout"]
    failed_seats = errored + timed_out_seats
    if failed_seats and len(failed_seats) == len(results):
        if inflight_set:
            updated_after_fail = (set(done_seats) - set(failed_seats)) - inflight_set
            return {
                "action": "wait_inflight",
                "next_targets": [],
                "next_mode": "chat",
                "reason_code": "waiting_inflight",
                "reason_text": t("autopilot.waiting_inflight", locale, busy=busy_str),
                "done_seats": updated_after_fail,
                "no_progress_streak": no_progress_streak,
                "stance_key": prev_stance_key,
                "pending_wakes": incoming_wakes,
                "pending_discuss": bool(pending_discuss),
            }
        if not allow_partial_failure_retry:
            if timed_out_seats:
                seats_str = ", ".join(f"@{h}" for h in timed_out_seats)
                return {
                    "action": "stop_andon",
                    "next_targets": [],
                    "next_mode": "chat",
                    "reason_code": "seat_timeout",
                    "reason_text": t("autopilot.stop.timeout", locale, seats=seats_str),
                    "done_seats": set(done_seats),
                    "no_progress_streak": no_progress_streak,
                    "stance_key": prev_stance_key,
                    "pending_wakes": [],
                    "pending_discuss": False,
                }
            seats_str = ", ".join(f"@{h}" for h in errored)
            return {
                "action": "stop_andon",
                "next_targets": [],
                "next_mode": "chat",
                "reason_code": "seat_error",
                "reason_text": t("autopilot.stop.error", locale, seats=seats_str),
                "done_seats": set(done_seats),
                "no_progress_streak": no_progress_streak,
                "stance_key": prev_stance_key,
                "pending_wakes": [],
                "pending_discuss": False,
            }

    need_human = [(h, s.get("reason") or "") for h, s in signals.items() if s["status"] == "need_human"]
    if need_human:
        detail = "; ".join(f"@{h}" + (f": {r}" if r and r != "human_question_detected" else "") for h, r in need_human)
        return {
            "action": "stop_andon",
            "next_targets": [],
            "next_mode": "chat",
            "reason_code": "need_human",
            "reason_text": t("autopilot.stop.need_human", locale, detail=detail),
            "done_seats": set(done_seats) - inflight_set,
            "no_progress_streak": no_progress_streak,
            "stance_key": prev_stance_key,
            "pending_wakes": [],
        }

    # Update cumulative Quorum set (Mattern credit tracking across participating seats).
    prev_done = set(done_seats)
    updated_done = set(prev_done) - inflight_set
    for h, sig in signals.items():
        st = sig["status"]
        if st in ("done", "handoff"):
            # `handoff` passes the baton to peer(s); sender is done unless woken by peer reply/dissent.
            updated_done.add(h)
        elif st in ("continue", "discuss", "error", "timeout"):
            updated_done.discard(h)

    all_explicit = bool(signals) and all(bool(s.get("explicit")) for s in signals.values())
    raw_dissent = bool((dissent or {}).get("detected"))
    # Explicit structured signals take precedence over heuristic keyword dissent regexes.
    has_dissent = bool(raw_dissent and not all_explicit and not failed_seats)
    discuss_requesters = [h for h, s in signals.items() if s["status"] == "discuss"]
    handoff_targets = _collect_handoff_targets(
        signals,
        mention_universe=mention_universe,
        participants=enabled_handles,
        prev_done=prev_done,
        updated_done=updated_done,
        inflight=inflight_set,
    )
    continue_seats = [h for h, s in signals.items() if s["status"] == "continue"]

    # Partition deferred wakes & handoffs between currently idle vs still in-flight seats.
    ready_wakes: List[str] = [h for h in incoming_wakes if h not in inflight_set]
    deferred_wakes: List[str] = [h for h in incoming_wakes if h in inflight_set]
    idle_handoff_targets: List[str] = []
    for tgt in handoff_targets:
        if tgt in inflight_set:
            if tgt not in deferred_wakes:
                deferred_wakes.append(tgt)
        elif tgt not in idle_handoff_targets:
            idle_handoff_targets.append(tgt)

    # If discussion/dissent/handoff/deferred-wake was raised, wake targeted peers out of `done`.
    discuss_requested = bool(has_dissent or discuss_requesters or pending_discuss)
    if discuss_requested:
        updated_done.clear()
    else:
        for tgt in idle_handoff_targets + ready_wakes:
            updated_done.discard(tgt)

    # Count strict Quorum progress only when genuine `done` seats grow (handoff ping-pong never resets stagnation).
    added_done = updated_done - prev_done
    newly_done = bool(
        added_done
        and len(updated_done) > len(prev_done)
        and any(signals.get(h, {}).get("status") == "done" for h in added_done)
    )

    # Active participants: start with the round's active participant set; expand only on explicit handoff/discuss/wakes.
    all_active = [h for h in enabled_handles if h]
    for tgt in handoff_targets + incoming_wakes + sync_peers_all:
        if tgt not in all_active and tgt in mention_universe:
            all_active.append(tgt)
    if discuss_requesters:
        for s in signals.values():
            if s["status"] == "discuss":
                for tgt in s.get("to") or []:
                    if tgt not in all_active and tgt in mention_universe:
                        all_active.append(tgt)
        if len(all_active) < 2 and len(mention_universe) >= 2:
            for h in mention_universe:
                if h not in all_active:
                    all_active.append(h)

    idle_active = [h for h in all_active if h not in inflight_set]
    idle_sync_peers = [h for h in sync_peers_all if h not in inflight_set]

    def _wait_inflight(
        *,
        wakes: Sequence[str] = deferred_wakes,
        done: Set[str] = updated_done,
        streak: int = no_progress_streak,
        s_key: str = prev_stance_key,
        keep_discuss: bool = bool(pending_discuss),
    ) -> Dict[str, Any]:
        return {
            "action": "wait_inflight",
            "next_targets": [],
            "next_mode": "discuss" if (clean_mode == "consensus" or keep_discuss) else "chat",
            "reason_code": "waiting_inflight",
            "reason_text": t("autopilot.waiting_inflight", locale, busy=busy_str),
            "done_seats": set(done),
            "no_progress_streak": streak,
            "stance_key": s_key,
            "pending_wakes": list(dict.fromkeys(wakes)),
            "pending_discuss": bool(keep_discuss),
        }

    # Quorum termination check (never close while ANY seat is still in-flight or has pending wakes/discuss/late sync).
    if not inflight_set and not deferred_wakes and not ready_wakes and not sync_peers_all and not pending_discuss:
        if clean_mode == "consensus":
            # In parallel Round 1 (`mode="chat"`) with >=2 participants, seats have not yet read each
            # other's answers — require at least one cross-check discussion round before declaring consensus.
            peers_saw_each_other = (len(all_active) < 2) or (round_num >= 2) or (phase == "discuss")
            if (
                peers_saw_each_other
                and not has_dissent
                and not discuss_requesters
                and not handoff_targets
                and not failed_seats
                and all(h in updated_done for h in all_active)
            ):
                return {
                    "action": "stop_done",
                    "next_targets": [],
                    "next_mode": "discuss",
                    "reason_code": "quorum_consensus",
                    "reason_text": t("autopilot.done.consensus", locale, rounds=round_num),
                    "done_seats": updated_done,
                    "no_progress_streak": 0,
                    "stance_key": "",
                    "pending_wakes": [],
                }
        else:
            if (
                not has_dissent
                and not discuss_requesters
                and not handoff_targets
                and not continue_seats
                and not failed_seats
                and all(h in updated_done for h in all_active)
            ):
                return {
                    "action": "stop_done",
                    "next_targets": [],
                    "next_mode": "chat",
                    "reason_code": "quorum_done",
                    "reason_text": t("autopilot.done.complete", locale, rounds=round_num),
                    "done_seats": updated_done,
                    "no_progress_streak": 0,
                    "stance_key": "",
                    "pending_wakes": [],
                }

    # Early wait checks while long-runner(s) are still in-flight (must run BEFORE max_rounds/stagnation!).
    if inflight_set:
        if clean_mode == "consensus":
            # Need >=2 idle seats to hold a peer discussion; once all idle seats agree, wait for the long-runner.
            if len(idle_active) < 2:
                return _wait_inflight()
            idle_already_converged = (
                (round_num >= 2 or phase == "discuss")
                and not has_dissent
                and not discuss_requesters
                and not idle_handoff_targets
                and not ready_wakes
                and not continue_seats
                and not failed_seats
                and all(h in updated_done for h in idle_active)
            )
            if idle_already_converged:
                return _wait_inflight()
        else:
            if discuss_requested:
                if len(idle_active) < 2:
                    # Single idle seat cannot discuss with itself — preserve `pending_discuss` and wake everyone once busy peer returns.
                    return _wait_inflight(
                        wakes=list(dict.fromkeys(list(deferred_wakes) + list(all_active))),
                        keep_discuss=True,
                    )
            elif not idle_handoff_targets and not ready_wakes and not any(h not in inflight_set for h in continue_seats):
                # No independent work/handoff for idle seats (e.g. all idle seats are done, or handoff target is busy,
                # or only a pure late-result sync is pending while another rolling wave is still finishing).
                return _wait_inflight()

    # Hard safety round cap (Andon-Cord).
    if round_cap_reached(round_num, max_rounds):
        return {
            "action": "stop_andon",
            "next_targets": [],
            "next_mode": "chat",
            "reason_code": "max_rounds",
            "reason_text": t("autopilot.stop.max_rounds", locale, max_rounds=cap_txt),
            "done_seats": updated_done,
            "no_progress_streak": no_progress_streak,
            "stance_key": prev_stance_key,
            "pending_wakes": deferred_wakes,
            "pending_discuss": False,
        }

    # Stagnation / Temporal-Decay Andon-Cord.
    stance_key = "|".join(
        f"{h}:{signals[h]['status']}:{','.join(signals[h].get('to') or [])}"
        for h in sorted(signals)
    ) + f"|dissent={int(has_dissent)}"

    if clean_mode == "consensus":
        late_sync_consensus = bool((late_list or sync_peers_all) and not inflight_set)
        signature = _build_progress_signature(signals, results)[0] if max_rounds == 0 else ""
        repeated = stance_key == prev_stance_key or bool(signature and signature in (seen_progress_sigs or ()))
        next_streak = no_progress_streak + 1 if round_num >= 2 and repeated and not late_sync_consensus else 0
        if late_sync_consensus:
            updated_done.clear()
        if next_streak >= 2:
            if inflight_set:
                return _wait_inflight(streak=next_streak, s_key=stance_key)
            return {
                "action": "stop_andon",
                "next_targets": [],
                "next_mode": "discuss",
                "reason_code": "stagnation",
                "reason_text": t("autopilot.stop.stagnation_discuss", locale),
                "done_seats": updated_done,
                "no_progress_streak": next_streak,
                "stance_key": stance_key,
                "pending_wakes": [],
            }
        next_targets = list(idle_active) if inflight_set else list(all_active)
        if inflight_set:
            reason_code = "rolling_discuss"
            reason_text = t(
                "autopilot.next.rolling",
                locale,
                round=round_num + 1,
                max_rounds=cap_txt,
                seats=", ".join(f"@{h}" for h in next_targets),
                busy=busy_str,
            )
        elif late_sync_consensus and late_list:
            reason_code = "late_result_sync"
            reason_text = t(
                "autopilot.next.late_sync",
                locale,
                round=round_num + 1,
                max_rounds=cap_txt,
                from_seats=", ".join(f"@{h}" for h in late_list),
                seats=", ".join(f"@{h}" for h in next_targets),
            )
        else:
            reason_code = "consensus_round"
            reason_text = t("autopilot.next.discuss", locale, round=round_num + 1, max_rounds=cap_txt)
        return {
            "action": "continue_discuss",
            "next_targets": next_targets,
            "next_mode": "discuss",
            "reason_code": reason_code,
            "reason_text": reason_text,
            "done_seats": updated_done,
            "no_progress_streak": next_streak,
            "stance_key": stance_key,
            "pending_wakes": deferred_wakes,
            "progress_sig": signature,
        }

    # `complete` mode: decide whether next round is a blocker/dissent discussion, handoff, late-sync, or continued work.
    has_late_progress = bool(late_list or idle_sync_peers)
    if discuss_requested:
        next_action = "continue_discuss"
        next_mode = "discuss"
        next_targets = list(idle_active) if inflight_set else list(all_active)
        if inflight_set:
            reason_code = "rolling_discuss"
            reason_text = t(
                "autopilot.next.rolling",
                locale,
                round=round_num + 1,
                max_rounds=cap_txt,
                seats=", ".join(f"@{h}" for h in next_targets),
                busy=busy_str,
            )
        else:
            reason_code = "blocker_discuss"
            reason_text = t("autopilot.next.blocker_discuss", locale, round=round_num + 1, max_rounds=cap_txt)
    elif idle_handoff_targets or ready_wakes:
        next_action = "continue_discuss"
        next_mode = "chat"
        wake_now = list(dict.fromkeys(idle_handoff_targets + ready_wakes))
        next_targets = [
            h
            for h in all_active
            if h not in inflight_set and (h in wake_now or h in continue_seats or h in idle_sync_peers)
        ]
        for h in wake_now:
            if h not in next_targets and h not in inflight_set:
                next_targets.append(h)
        for h in next_targets:
            updated_done.discard(h)
        if inflight_set:
            reason_code = "rolling_handoff"
            reason_text = t(
                "autopilot.next.rolling",
                locale,
                round=round_num + 1,
                max_rounds=cap_txt,
                seats=", ".join(f"@{h}" for h in next_targets),
                busy=busy_str,
            )
        else:
            reason_code = "peer_handoff"
            reason_text = t(
                "autopilot.next.handoff",
                locale,
                round=round_num + 1,
                max_rounds=cap_txt,
                seats=", ".join(f"@{h}" for h in wake_now),
            )
    elif idle_sync_peers and not inflight_set:
        next_action = "continue_work"
        next_mode = "chat"
        next_targets = [h for h in all_active if h in idle_sync_peers or h not in updated_done]
        for h in idle_sync_peers:
            updated_done.discard(h)
        reason_code = "late_result_sync"
        from_str = ", ".join(f"@{h}" for h in (late_list or [h for h in all_active if h not in idle_sync_peers]))
        reason_text = t(
            "autopilot.next.late_sync",
            locale,
            round=round_num + 1,
            max_rounds=cap_txt,
            from_seats=from_str or "@peer",
            seats=", ".join(f"@{h}" for h in next_targets),
        )
    else:
        next_action = "continue_work"
        next_mode = "chat"
        # Selective continuation: only non-done, idle active participants continue.
        next_targets = [h for h in all_active if h not in updated_done and h not in inflight_set]
        if not next_targets:
            if inflight_set:
                return _wait_inflight()
            next_targets = list(all_active)
        if inflight_set:
            reason_code = "rolling_work"
            reason_text = t(
                "autopilot.next.rolling",
                locale,
                round=round_num + 1,
                max_rounds=cap_txt,
                seats=", ".join(f"@{h}" for h in next_targets),
                busy=busy_str,
            )
        else:
            reason_code = "work_remaining"
            reason_text = t(
                "autopilot.next.work",
                locale,
                round=round_num + 1,
                max_rounds=cap_txt,
                seats=", ".join(f"@{h}" for h in next_targets),
            )

    progress_sig, has_substantive_reason = _build_progress_signature(signals, results)
    seen_sigs: Set[str] = {str(s) for s in (seen_progress_sigs or ()) if s}
    if prev_progress_sig:
        seen_sigs.add(str(prev_progress_sig))
    is_repeated_sig = bool(progress_sig and progress_sig in seen_sigs)
    hard_progress = bool(
        workspace_changed
        or artifact_changed
        or (newly_done and (max_rounds != 0 or not is_repeated_sig))
        or has_late_progress
        or ((phase != next_mode) and not is_repeated_sig)
    )
    if hard_progress:
        next_streak = 0
        stagnation_limit = 2
    else:
        # Prose-only rounds NEVER reset `no_progress_streak` indefinitely; grant strictly bounded
        # grace rounds only for genuinely new, non-repeated substantive progress (never handoff loops).
        next_streak = no_progress_streak + 1
        if is_repeated_sig or not has_substantive_reason or handoff_targets:
            stagnation_limit = 2
        elif workspace_scan_capped:
            stagnation_limit = 4
        else:
            stagnation_limit = 3

    if next_streak >= stagnation_limit:
        if inflight_set:
            return _wait_inflight(streak=next_streak, s_key=stance_key)
        stag_key = "autopilot.stop.stagnation_work_truncated" if workspace_scan_capped else "autopilot.stop.stagnation_work"
        return {
            "action": "stop_andon",
            "next_targets": [],
            "next_mode": "chat",
            "reason_code": "stagnation",
            "reason_text": t(stag_key, locale),
            "done_seats": updated_done,
            "no_progress_streak": next_streak,
            "stance_key": stance_key,
            "progress_sig": progress_sig,
            "workspace_scan_capped": workspace_scan_capped,
            "pending_wakes": [],
        }

    return {
        "action": next_action,
        "next_targets": next_targets,
        "next_mode": next_mode,
        "reason_code": reason_code,
        "reason_text": reason_text,
        "done_seats": updated_done,
        "no_progress_streak": next_streak,
        "stance_key": stance_key,
        "progress_sig": progress_sig,
        "workspace_scan_capped": workspace_scan_capped,
        "pending_wakes": deferred_wakes,
        "pending_discuss": False,
    }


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
    last_tok = _safe_num(
        (last_obj.get("totalTokens") or last_obj.get("inputTokens")) if last_obj else 0
    )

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
            if pct >= float(window_pct_threshold):
                return True, f"{round(pct)}% ({round(last_tok / 1000)}k/{round(ctx_win / 1000)}k)"
            # Large 1M+ context windows (e.g. Antigravity ACP) degrade latency well before 75%;
            # cap active context by token count so Carbon/Neon stay fast.
            if caps.active_context_compaction and active_tokens_threshold > 0 and last_tok >= float(active_tokens_threshold):
                return True, f"{round(last_tok / 1000)}k ctx"
        return False, ""

    # 2. Cumulative session token counters (a native-compaction seat whose usage reports no context window)
    last_turn_in = _safe_num(last_usage.get("last_turn_input_tokens"))
    if caps.active_context_compaction and active_tokens_threshold > 0 and last_turn_in >= float(active_tokens_threshold):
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
