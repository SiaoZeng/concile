"""Parsing of ACP v1 payloads (pure functions): capabilities, content blocks, commands, session config.

ACP agents send camelCase field names; some older ones snake_case. Every reader accepts both.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Tuple

from concile.redaction import redact_text

ACP_PROTOCOL_VERSION = 1

# `session/update` types after normalization (`sessionUpdate` lower-cased; camelCase aliases included).
MESSAGE_CHUNK_UPDATES = frozenset({"agent_message_chunk", "agentmessagechunk"})
THOUGHT_CHUNK_UPDATES = frozenset({"agent_thought_chunk", "agentthoughtchunk"})
TOOL_CALL_UPDATES = frozenset({"tool_call", "toolcall"})
TOOL_CALL_PROGRESS_UPDATES = frozenset({"tool_call_update", "toolcallupdate"})
COMMANDS_UPDATES = frozenset({"available_commands_update", "availablecommandsupdate"})
USAGE_UPDATES = frozenset({"usage_update", "usageupdate"})
PLAN_UPDATE = "plan"
# Updates that carry agent output and may therefore open a continuation turn (usage, mode and command
# updates alone are bookkeeping, not output).
OUTPUT_UPDATES = MESSAGE_CHUNK_UPDATES | THOUGHT_CHUNK_UPDATES | TOOL_CALL_UPDATES | TOOL_CALL_PROGRESS_UPDATES | {PLAN_UPDATE}
TERMINAL_TOOL_STATUSES = frozenset({"completed", "done", "failed", "error", "cancelled", "canceled", "rejected", "denied"})
CANCELLED_STOP_REASONS = frozenset({"cancelled", "canceled"})
FAILED_STOP_REASONS = frozenset({"error", "failed"})
# ACP v1 `StopReason`s besides `end_turn` / `cancelled`: the agent declined the prompt (a failed turn), or it
# stopped before finishing its answer (a completed turn whose answer is incomplete).
REFUSAL_STOP_REASONS = frozenset({"refusal"})
INCOMPLETE_STOP_REASONS = frozenset({"max_tokens", "max_turn_requests"})
STOP_REASONS = ({"end_turn"} | CANCELLED_STOP_REASONS | FAILED_STOP_REASONS
                | REFUSAL_STOP_REASONS | INCOMPLETE_STOP_REASONS)
# `data` fields of an agent error object that carry the real cause behind a generic message (the ACP SDKs answer
# `Internal error` with e.g. `data.details`), and how much of each a failure text keeps.
ERROR_DATA_FIELDS = ("details", "message")
ERROR_DATA_CHARS = 500

# ACP camelCase usage of a `session/prompt` result -> Concile's canonical snake_case keys.
PROMPT_USAGE_KEYS: Tuple[Tuple[str, str], ...] = (
    ("inputTokens", "input_tokens"),
    ("outputTokens", "output_tokens"),
    ("thoughtTokens", "thinking_tokens"),
    ("cachedReadTokens", "cache_read_tokens"),
    ("totalTokens", "total_tokens"),
)


def either(mapping: Any, camel: str, snake: str, kind: type) -> Any:
    """`mapping[camel]` or `mapping[snake]` when it has type `kind`, else an empty `kind()`."""
    if not isinstance(mapping, Mapping):
        return kind()
    for key in (camel, snake):
        value = mapping.get(key)
        if isinstance(value, kind):
            return value
    return kind()


def prompt_stop_reason(result: Any) -> str:
    """Accept either spelling, but never infer success from missing or contradictory data."""
    if not isinstance(result, dict):
        return ""
    values = [result[key] for key in ("stopReason", "stop_reason") if key in result]
    if not values or not all(isinstance(value, str) for value in values):
        return ""
    reason = values[0].strip().lower()
    return reason if reason in STOP_REASONS and all(v.strip().lower() == reason for v in values) else ""


def session_id_of(params: Any) -> str:
    return str(params.get("sessionId") or params.get("session_id") or "") if isinstance(params, Mapping) else ""


def cap_enabled(mapping: Any, *keys: str) -> bool:
    """A capability flag: a bool, `{supported: bool}`, any other object (= supported) or a truthy value."""
    if not isinstance(mapping, Mapping):
        return False
    for key in keys:
        if key in mapping:
            val = mapping[key]
            if isinstance(val, bool):
                return val
            if isinstance(val, Mapping):
                if isinstance(val.get("supported"), bool):
                    return val["supported"]
                return True
            if val is not None:
                return bool(val)
    return False


def update_type(update: Mapping[str, Any]) -> str:
    """The raw `sessionUpdate` type of an update (`session_update` / `type` for older agents)."""
    return str(update.get("sessionUpdate") or update.get("session_update") or update.get("type") or "").strip()


def extract_content_text(content: Any) -> str:
    """Text of an ACP content payload (single block, list of blocks, or plain string)."""
    if isinstance(content, str):
        return content
    if isinstance(content, Mapping):
        ctype = str(content.get("type") or "").strip().lower()
        if ctype in ("", "text", "thought", "thinking"):
            for key in ("text", "thinking"):
                val = content.get(key)
                if isinstance(val, str):
                    return val
        if isinstance(content.get("content"), (Mapping, list, str)):
            return extract_content_text(content["content"])
        return ""
    if isinstance(content, list):
        return "".join(extract_content_text(item) for item in content)
    return ""


def chunk_text(update: Mapping[str, Any]) -> str:
    return extract_content_text(update.get("content") if "content" in update else update.get("text"))


def update_opens_continuation(utype_norm: str, update: Mapping[str, Any]) -> bool:
    """True when a settled-session update carries agent output (non-blank text, tool or plan activity)."""
    if utype_norm not in OUTPUT_UPDATES:
        return False
    if utype_norm in MESSAGE_CHUNK_UPDATES or utype_norm in THOUGHT_CHUNK_UPDATES:
        return bool(chunk_text(update).strip())
    return True


def normalize_available_commands(raw_commands: Any) -> List[Dict[str, Any]]:
    """`available_commands_update` entries -> `{name, description[, input]}` (deduplicated, redacted)."""
    if not isinstance(raw_commands, list):
        return []
    out: List[Dict[str, Any]] = []
    seen = set()
    for item in raw_commands:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or "").strip().lstrip("/")
        if not name or name in seen:
            continue
        seen.add(name)
        entry: Dict[str, Any] = {"name": name, "description": redact_text(str(item.get("description") or "").strip())}
        if item.get("input") is not None:
            entry["input"] = item["input"]
        out.append(entry)
    return out


def commands_of_update(update: Mapping[str, Any]) -> List[Dict[str, Any]]:
    raw = update.get("availableCommands") if "availableCommands" in update else update.get(
        "available_commands", update.get("commands"))
    return normalize_available_commands(raw)


# --------------------------------------------------------------------------- session config (models)


def _config_options(settings: Any) -> List[Any]:
    options = (settings.get("configOptions") or settings.get("config_options") or []) if isinstance(settings, Mapping) else []
    return options if isinstance(options, list) else []


def _model_card(mid: str, name: str = "", group: str = "") -> Optional[Dict[str, Any]]:
    clean_id = str(mid or "").strip()
    if not clean_id:
        return None
    disp = str(name or "").strip() or (clean_id.rsplit("/", 1)[-1] if "/" in clean_id else clean_id)
    grp = str(group or "").strip()
    if not grp and "/" in clean_id and not clean_id.startswith("/"):
        grp = clean_id.split("/", 1)[0]
    entry: Dict[str, Any] = {"id": clean_id, "displayName": disp, "defaultEffort": "medium", "efforts": ["medium"]}
    if grp:
        entry["group"] = grp
    return entry


def _model_option_cards(option: Mapping[str, Any]) -> List[Optional[Dict[str, Any]]]:
    cards: List[Optional[Dict[str, Any]]] = []
    raw_opts = option.get("options") or option.get("values") or []
    for item in raw_opts if isinstance(raw_opts, list) else []:
        if isinstance(item, str):
            cards.append(_model_card(item))
        elif isinstance(item, Mapping) and isinstance(item.get("options"), list):
            grp_name = str(item.get("name") or item.get("group") or "")
            cards.extend(_model_card(str(sub.get("value") or sub.get("id") or ""), str(sub.get("name") or ""), grp_name)
                         for sub in item["options"] if isinstance(sub, Mapping))
        elif isinstance(item, Mapping):
            cards.append(_model_card(str(item.get("value") or item.get("id") or ""), str(item.get("name") or "")))
    return cards


def session_models(settings: Any) -> List[Dict[str, Any]]:
    """Selectable model cards from ACP `configOptions` (category/id `model`) or `models.availableModels`."""
    if not isinstance(settings, Mapping):
        return []
    cards: List[Optional[Dict[str, Any]]] = []
    for option in _config_options(settings):
        if isinstance(option, Mapping) and (option.get("category") == "model" or option.get("id") == "model"):
            cards.extend(_model_option_cards(option))
    models_obj = settings.get("models")
    if isinstance(models_obj, Mapping):
        avail = models_obj.get("availableModels") or models_obj.get("available_models") or []
        for item in avail if isinstance(avail, list) else []:
            if isinstance(item, str):
                cards.append(_model_card(item))
            elif isinstance(item, Mapping):
                cards.append(_model_card(str(item.get("modelId") or item.get("model_id") or item.get("id") or ""),
                                         str(item.get("name") or item.get("displayName") or "")))
    found: List[Dict[str, Any]] = []
    seen = set()
    for card in cards:
        if card is not None and card["id"] not in seen:
            seen.add(card["id"])
            found.append(card)
    return found


def model_option(settings: Any) -> Tuple[str, str]:
    """`(config option id, current model)`; option id '' when only `models.currentModelId` is known."""
    for option in _config_options(settings):
        if isinstance(option, Mapping) and option.get("id") and (option.get("category") == "model" or option["id"] == "model"):
            return str(option["id"]), str(option.get("currentValue") or option.get("current_value") or "")
    models = settings.get("models") if isinstance(settings, Mapping) else None
    if isinstance(models, Mapping):
        return "", str(models.get("currentModelId") or models.get("current_model_id") or "")
    return "", ""


def thought_level_option(settings: Any) -> Tuple[str, str, List[str]]:
    """`(config option id, current level, allowed levels)` of the `thought_level` option ('' when absent)."""
    for option in _config_options(settings):
        if isinstance(option, Mapping) and option.get("id") and (
                option.get("category") == "thought_level" or option["id"] == "thought_level"):
            allowed = [str(entry["value"]).strip().lower() for entry in option.get("options") or ()
                       if isinstance(entry, Mapping) and entry.get("value")]
            current = str(option.get("currentValue") or option.get("current_value") or "").strip().lower()
            return str(option["id"]), current, allowed
    return "", "", []


def remote_error_text(message: str, data: Any) -> str:
    """Failure text of an agent's error object: its message plus the string `data.details` / `data.message`.

    Each `data` string is redacted before it is cut to `ERROR_DATA_CHARS`, so a cut never leaves a partial secret
    that redaction would no longer recognise. Classification stays with `providers.failure`; this only feeds it.
    """
    parts = [str(message or "").strip()]
    if isinstance(data, Mapping):
        for key in ERROR_DATA_FIELDS:
            value = data.get(key)
            if not isinstance(value, str):
                continue
            clean = redact_text(value.strip())[:ERROR_DATA_CHARS].strip()
            if clean and clean not in parts:
                parts.append(clean)
    return ": ".join(part for part in parts if part)
