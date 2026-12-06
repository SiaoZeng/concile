"""Pi `--mode rpc` wire protocol: constants, codec, access policy, record helpers, turn usage (task 3E).

Verified against `pi 1.6.0` (`docs/rpc.md`, `docs/rpc-commands.md`, `docs/json.md`). Pi speaks typed JSON
lines instead of JSON-RPC: commands are `{"id", "type": <command>, ...args}`, answers are
`{"type": "response", "id", "command", "success", "data" | "error"}`, agent events are typed records
without an id, and `extension_ui_request` (with an id) asks the client for a dialog answer.
`PiRpcCodec` maps that dialect onto the `Inbound` kinds of `providers.transport.JsonRpcConnection`.

Stdlib only; imports no adapter (`concile.pi_adapter` builds on this module).
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from concile.providers.transport.rpc_connection import Inbound
from concile.redaction import redact_text

DRIVER = "pi"  # driver kind, default instance id and credential-table driver (`child_seat_env`)
LABEL = "Pi"  # provider name in user-facing messages
TRANSPORT = "pi_rpc_stdio"  # `SessionBound.transport` / result `transport`
BIN_ENV = "CONCILE_PI_BIN"

PI_READ_ONLY_TOOLS = "read,grep,find,ls"
PI_THINKING_LEVELS: Tuple[str, ...] = ("off", "minimal", "low", "medium", "high", "xhigh", "max")

# Implementation-defined JSON-RPC server error code for a Pi `response` with `success: false`
# (-32000 OVERLOADED and -32001 CONNECTION_CLOSED belong to the transport).
COMMAND_FAILED = -32002
EXTENSION_UI_REQUEST = "extension_ui_request"
EXTENSION_UI_RESPONSE = "extension_ui_response"

FALLBACK_MODELS: Tuple[Mapping[str, Any], ...] = (
    {
        "id": "anthropic/claude-sonnet-4-5",
        "modelId": "claude-sonnet-4-5",
        "provider": "anthropic",
        "displayName": "Claude Sonnet 4.5 (Pi fallback)",
        "defaultEffort": "medium",
        "efforts": ("off", "low", "medium", "high"),
        "reasoning": True,
    },
    {
        "id": "openai/gpt-5",
        "modelId": "gpt-5",
        "provider": "openai",
        "displayName": "GPT-5 (Pi fallback)",
        "defaultEffort": "medium",
        "efforts": ("off", "low", "medium", "high", "xhigh"),
        "reasoning": True,
    },
)


def fallback_models() -> List[Dict[str, Any]]:
    """Fresh copies of the static catalog used when Pi cannot list its models."""
    return [dict(m, efforts=list(m["efforts"])) for m in FALLBACK_MODELS]


# --------------------------------------------------------------------------- binary and access policy


def find_pi_bin() -> Optional[str]:
    override = (os.environ.get(BIN_ENV) or "").strip()
    if override and Path(override).is_file():
        return override
    found = shutil.which(DRIVER)
    if found:
        return found
    for candidate in (Path("/opt/homebrew/bin") / DRIVER, Path("/usr/local/bin") / DRIVER,
                      Path.home() / ".local" / "bin" / DRIVER):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def resolve_pi_access_policy(access_mode: str) -> Dict[str, Any]:
    """Return configured vs. effective access policy for Pi (`pi --mode rpc`).

    - `read-only`: Verified via `--tools read,grep,find,ls --no-mcp --no-extensions`
      (`blocks_file_writes=True`, `blocks_shell=True`, `blocks_mcp_mutations=True`).
    - `workspace-edit`: unavailable until Pi can enforce the workspace boundary.
    - `full-access` / `turbo`: Default full Pi toolset.
    """
    norm = (access_mode or "read-only").strip().lower()
    if norm == "read-only":
        return {
            "configured_access_mode": "read-only",
            "effective_access_mode": "read-only",
            "enforceable": True,
            "blocked": False,
            "enforcement": "pi_tools_read_only_no_mcp_no_ext",
            "blocks_file_writes": True,
            "blocks_shell": True,
            "blocks_mcp_mutations": True,
            "reason_key": "",
            "cli_flags": ["--tools", PI_READ_ONLY_TOOLS, "--no-mcp", "--no-extensions"],
        }
    if norm in ("full-access", "turbo", "danger-full-access"):
        return {
            "configured_access_mode": norm,
            "effective_access_mode": "full-access",
            "enforceable": True,
            "blocked": False,
            "enforcement": "pi_full_tools",
            "blocks_file_writes": False,
            "blocks_shell": False,
            "blocks_mcp_mutations": False,
            "reason_key": "",
            "cli_flags": [],
        }
    return {
        "configured_access_mode": norm,
        "effective_access_mode": "unavailable",
        "enforceable": False,
        "blocked": True,
        "enforcement": "pi_workspace_boundary_unverified",
        "blocks_file_writes": False,
        "blocks_shell": False,
        "blocks_mcp_mutations": False,
        "reason_key": "policy.unverified_tool_boundary",
        "cli_flags": [],
    }


# --------------------------------------------------------------------------- record helpers


def normalize_thinking_level(raw: Optional[str]) -> str:
    val = (raw or "").strip().lower()
    return val if val in PI_THINKING_LEVELS else ""


def pi_state_is_idle(data: Mapping[str, Any]) -> bool:
    """`get_state` reports no streaming, no compaction and no queued steering/follow-up message."""
    pending = data.get("pendingMessageCount")
    try:
        pending_count = int(pending) if pending is not None else 0
    except (TypeError, ValueError):
        pending_count = 0
    return data.get("isStreaming") is not True and data.get("isCompacting") is not True and pending_count == 0


def extract_message_blocks(message: Any) -> Tuple[str, str]:
    """Return `(text, thinking)` extracted from a Pi assistant message object."""
    if not isinstance(message, dict):
        return "", ""
    content = message.get("content")
    if isinstance(content, str):
        return content, ""
    if not isinstance(content, list):
        return "", ""
    text_parts: List[str] = []
    think_parts: List[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "").strip().lower()
        if btype == "text" and isinstance(block.get("text"), str):
            text_parts.append(block["text"])
        elif btype in ("thinking", "reasoning"):
            val = block.get("thinking") if isinstance(block.get("thinking"), str) else block.get("text")
            if isinstance(val, str) and val:
                think_parts.append(val)
    return "".join(text_parts), "".join(think_parts)


def normalize_pi_models(raw_models: Any) -> List[Dict[str, Any]]:
    """`get_available_models` entries as catalog models (`provider/id` ids, efforts from the thinking map)."""
    if not isinstance(raw_models, list):
        return []
    out: List[Dict[str, Any]] = []
    seen = set()
    for item in raw_models:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "").strip()
        if not mid:
            continue
        provider = str(item.get("provider") or "").strip()
        full_id = f"{provider}/{mid}" if provider else mid
        if full_id in seen:
            continue
        seen.add(full_id)
        reasoning = bool(item.get("reasoning", False))
        tmap = item.get("thinkingLevelMap") if isinstance(item.get("thinkingLevelMap"), dict) else {}
        if reasoning:
            efforts = [lvl for lvl in PI_THINKING_LEVELS if (not tmap) or (lvl in tmap)]
            if not efforts:
                efforts = ["off", "low", "medium", "high"]
        else:
            efforts = ["off"]
        out.append(
            {
                "id": full_id,
                "modelId": mid,
                "provider": provider,
                "displayName": str(item.get("name") or full_id),
                "defaultEffort": "medium" if "medium" in efforts else efforts[0],
                "efforts": efforts,
                "reasoning": reasoning,
                "contextWindow": item.get("contextWindow"),
            }
        )
    return out


# --------------------------------------------------------------------------- codec


class PiRpcCodec:
    """Pi's typed records on `JsonRpcConnection` (request ids `pi-<n>`, one dispatch lane).

    * commands → `{"id", "type": <method>, **params}`; a `response` settles the request with `data`
      (`success: true`) or a `COMMAND_FAILED` remote error carrying Pi's `error` text;
    * `extension_ui_request` with an id → a server request; every answer is `extension_ui_response`, and any
      error answer (handler failure, overload, unknown method) is the fail-closed `cancelled: true`;
    * every other typed record → a notification named by its `type` with the whole record as params.

    `on_notification` runs on the reader thread for every notification right before it is routed, so the
    adapter can tell when every frame read before a connection termination has been handled.
    """

    def __init__(self, *, on_notification: Optional[Callable[[], None]] = None) -> None:
        self._on_notification = on_notification

    def make_id(self, seq: int) -> str:
        return f"{DRIVER}-{seq}"

    def encode_request(self, req_id: Any, method: str, params: Any) -> Dict[str, Any]:
        return {"id": req_id, "type": method, **(params or {})}

    def encode_notification(self, method: str, params: Any) -> Dict[str, Any]:
        return {"type": method, **(params or {})}

    def encode_result(self, request: Inbound, result: Any) -> Dict[str, Any]:
        return {"type": EXTENSION_UI_RESPONSE, "id": request.id, **(result or {})}

    def encode_error(self, request: Inbound, code: int, message: str, data: Any = None) -> Dict[str, Any]:
        return {"type": EXTENSION_UI_RESPONSE, "id": request.id, "cancelled": True}

    def decode(self, msg: Dict[str, Any]) -> Optional[Inbound]:
        kind = msg.get("type")
        if not isinstance(kind, str) or not kind:
            return None
        if kind == "response":
            if msg.get("success"):
                return Inbound("response", id=msg.get("id"), result=msg.get("data"))
            command = str(msg.get("command") or "")
            message = str(msg.get("error") or f"command `{command}` failed")
            return Inbound("response", id=msg.get("id"), error={"code": COMMAND_FAILED, "message": message})
        if kind == EXTENSION_UI_REQUEST and msg.get("id") is not None:
            return Inbound("request", id=msg["id"], method=kind, params=msg)
        if self._on_notification is not None:
            self._on_notification()
        return Inbound("notification", method=kind, params=msg)


# --------------------------------------------------------------------------- usage


def _amount(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _add(into: Dict[str, Any], source: Mapping[str, Any]) -> None:
    for key, value in source.items():
        num = _amount(value)
        if num is not None:
            into[key] = into.get(key, 0) + num


class PiTurnUsage:
    """Usage of one Concile turn: the sum over every assistant message Pi finished in it (P2-11).

    Pi reports usage per assistant message: on `message_end`, repeated by the `turn_end` of the same
    message and once more in the `messages` of `agent_end`. A turn with tool calls, auto-retries or
    steering spans several messages, so their counts and costs are summed; the repeats are not counted
    again. Snapshots from `message_update` are cumulative within the open message and replace each other;
    a message that never reports a final usage (crash, abort, sparse streams) contributes its last snapshot.
    """

    def __init__(self) -> None:
        self._tokens: Dict[str, Any] = {}
        self._cost: Dict[str, Any] = {}
        self._open: Optional[Mapping[str, Any]] = None  # snapshot of the message being streamed
        self._ended_unpaired = False  # a `message_end` was counted; the next `turn_end` repeats that message
        self._counted_in_run = 0
        self.messages = 0

    def snapshot(self, usage: Any) -> None:
        if isinstance(usage, Mapping) and usage:
            self._open = usage

    def run_started(self) -> None:
        """`agent_start` / `auto_retry_start`: a new low-level run (its `agent_end` repeats only its messages)."""
        self._counted_in_run = 0
        self._ended_unpaired = False

    def message_end(self, usage: Any) -> None:
        self._count(usage)
        self._ended_unpaired = True

    def turn_end(self, usage: Any) -> None:
        if self._ended_unpaired:
            self._ended_unpaired = False
            self._open = None
            return
        self._count(usage)

    def agent_end(self, last_assistant_usage: Any) -> None:
        if self._open is not None:
            self._count(None)
        elif not self._counted_in_run:
            self._count(last_assistant_usage)

    def _count(self, usage: Any) -> None:
        source = usage if isinstance(usage, Mapping) and usage else self._open
        self._open = None
        if source is None:
            return
        _add(self._tokens, source)
        if isinstance(source.get("cost"), Mapping):
            _add(self._cost, source["cost"])
        self.messages += 1
        self._counted_in_run += 1

    def cost(self) -> Dict[str, Any]:
        """Summed `cost` object (`total` in USD), including the open message's snapshot."""
        out = dict(self._cost)
        if self._open is not None and isinstance(self._open.get("cost"), Mapping):
            _add(out, self._open["cost"])
        return out

    def as_dict(self) -> Dict[str, Any]:
        """Pi-shaped usage (`input`, `output`, `cacheRead`, `cacheWrite`, `totalTokens`, ...) plus the
        `input_tokens` / `output_tokens` aliases the turn engine reads; empty when Pi reported nothing."""
        out = dict(self._tokens)
        if self._open is not None:
            _add(out, self._open)
        if not out:
            return {}
        cost = self.cost()
        if cost:
            out["cost"] = cost
        if "input" in out:
            out["input_tokens"] = out["input"]
        if "output" in out:
            out["output_tokens"] = out["output"]
        return out


def failure_text(record: Mapping[str, Any], default: str) -> str:
    """Redacted error text of an assistant message / stream error record."""
    return redact_text(str(record.get("errorMessage") or record.get("message") or default))
