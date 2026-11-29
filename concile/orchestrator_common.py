"""Shared mention routing, dissent detection, and provider metadata constants."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence

from concile.i18n import t

_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_])@([A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._-]{0,63})")

_POS_RE = re.compile(
    r"\b(?:approve|approved|agree|lgtm|safe|yes|recommend(?:ed)?|pass(?:ed|es)?|proceed|zustimm|einverstanden|sinnvoll)\b",
    re.IGNORECASE,
)
_NEG_RE = re.compile(
    r"\b(?:reject|rejected|disagree|block(?:ed|ing)?|unsafe|no|do not|don't|fail(?:s|ed|ure)?|critical bug|vulnerability|widerspruch|riskant|ablehn|dagegen)\b",
    re.IGNORECASE,
)


_ALL_SEATS = frozenset(("all", "alle", "everyone", "全部", "所有"))
_PROVIDER_ALIASES = {"agy": "antigravity", "gemini": "antigravity", "gpt": "codex", "chatgpt": "codex", "openai": "codex"}


def parse_mentions(
    text: str, seat_configs: Sequence[Dict[str, Any]], *, locale: Optional[str] = None, include_disabled: bool = False,
) -> List[Dict[str, Any]]:
    """Resolve each explicit recipient before permitting any dispatch."""
    enabled = [cfg for cfg in seat_configs if cfg.get("enabled")]
    tokens = [match.group(1).lower().rstrip(".") for match in _MENTION_RE.finditer(text or "")]
    if not tokens:
        return enabled
    selected = {}
    by_handle = {cfg["handle"].lower(): cfg for cfg in seat_configs}
    for tok in tokens:
        if tok in _ALL_SEATS:
            selected.update((cfg["handle"], cfg) for cfg in enabled)
            continue
        if tok in by_handle:
            matches = [by_handle[tok]]
        else:
            provider = _PROVIDER_ALIASES.get(tok, tok)
            matches = [cfg for cfg in seat_configs if cfg.get("provider") == provider]
            if not matches:
                for cfg in seat_configs:
                    fields = " ".join(str(cfg.get(k) or "") for k in ("model", "label", "profile")).lower()
                    if tok in re.split(r"[^a-z0-9.]+", fields) or (len(tok) >= 3 and tok in fields):
                        matches.append(cfg)
        if not include_disabled:
            matches = [cfg for cfg in matches if cfg.get("enabled")]
        if len(matches) != 1:
            raise ValueError(t("dispatch.recipient", locale, seat=tok))
        selected[matches[0]["handle"]] = matches[0]
    return list(selected.values())


def detect_dissent(entries: Sequence[Dict[str, Any]], *, locale: Optional[str] = None) -> Dict[str, Any]:
    notes: List[str] = []
    failed = [e["handle"] for e in entries if not e.get("ok", True)]
    succeeded = [e for e in entries if e.get("ok", True) and str(e.get("text") or "").strip()]
    if failed and succeeded:
        notes.append(t("dissent.partial_failure", locale, handles=", ".join(f"@{h}" for h in failed)))
    pos_handles: List[str] = []
    neg_handles: List[str] = []
    for item in succeeded:
        head = str(item.get("text") or "")[:1500]
        pos = len(_POS_RE.findall(head))
        neg = len(_NEG_RE.findall(head))
        if pos > neg and pos >= 1:
            pos_handles.append(item["handle"])
        elif neg > pos and neg >= 1:
            neg_handles.append(item["handle"])
    if pos_handles and neg_handles:
        notes.append(
            t(
                "dissent.divergent",
                locale,
                pos=", ".join(f"@{h}" for h in pos_handles),
                neg=", ".join(f"@{h}" for h in neg_handles),
            )
        )
    return {"detected": bool(notes), "notes": notes}


CATALOG_TTL_SECONDS = 300.0
_CATALOG_PROVIDER_TIMEOUT = 30.0

_ACCESS_MODES: Dict[str, List[Dict[str, str]]] = {
    "antigravity": [
        {"id": "read-only", "label": "Read-Only"},
        {"id": "workspace-edit", "label": "Accept Edits"},
        {"id": "turbo", "label": "Turbo Mode"},
    ],
    "codex": [
        {"id": "read-only", "label": "Read-Only"},
        {"id": "workspace-edit", "label": "Workspace Write"},
        {"id": "full-access", "label": "Full Access"},
    ],
    "claude": [
        {"id": "read-only", "label": "Plan (Read-Only)"},
        {"id": "workspace-edit", "label": "Accept Edits"},
        {"id": "full-access", "label": "Full Access"},
    ],
    "hermes": [
        {"id": "read-only", "label": "Read-Only (Unavailable)"},
        {"id": "workspace-edit", "label": "Workspace Edit (Unavailable)"},
        {"id": "full-access", "label": "Full Access (Yolo)"},
    ],
    "opencode": [
        {"id": "read-only", "label": "Read-Only"},
        {"id": "workspace-edit", "label": "Accept Edits"},
        {"id": "full-access", "label": "Full Access"},
    ],
    "pi": [
        {"id": "read-only", "label": "Read-Only"},
        {"id": "workspace-edit", "label": "Workspace Write"},
        {"id": "full-access", "label": "Full Access"},
    ],
    "acp": [
        {"id": "read-only", "label": "Read-Only"},
        {"id": "workspace-edit", "label": "Accept Edits"},
        {"id": "full-access", "label": "Full Access"},
    ],
}
_PROVIDER_LABELS = {
    "antigravity": "Antigravity (Gemini / Claude)",
    "codex": "ChatGPT / Codex",
    "claude": "Claude Code",
    "hermes": "Hermes Agent",
    "opencode": "OpenCode (ACP)",
    "pi": "Pi Coding Agent (RPC)",
    "acp": "ACP Agent",
}
_ACP_PROVIDERS = ("opencode", "acp", "hermes_acp")
_ACCESS_MODES["hermes_acp"] = _ACCESS_MODES["acp"]
_PROVIDER_LABELS["hermes_acp"] = "Hermes (ACP)"
_DURABLE_GOAL_PROVIDERS = frozenset({"codex", "antigravity", "claude"})

