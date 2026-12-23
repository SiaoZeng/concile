"""Claude Code model discovery through the SDK initialization handshake (no user turn)."""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from typing import Any, Callable, Dict, List, Optional, Tuple

from concile.log import get_logger
from concile.proc_utils import child_seat_env, popen_group_kwargs, remember_process_group, terminate_tree
from concile.providers import compat
from concile.redaction import validate_cli_token

logger = get_logger(__name__)

CLI_NAME = "Claude Code"
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
_ALIASES = ("opus", "sonnet", "fable", "haiku")
_VERSIONED = re.compile(r"claude-(opus|sonnet|fable|haiku)-(\d{1,2})(?:-(\d{1,2}))?(?:-\d{8})?", re.ASCII)
# The model-specific minimum in Claude Code's model configuration guide.
_MIN_CLI = {"claude-opus-5-6": "2.1.354", "claude-sonnet-5-6": "2.1.354"}
_TIMEOUT = 7.0
_REQUEST = b'{"type":"control_request","request_id":"catalog","request":{"subtype":"initialize"}}\n'


def versioned_id(value: Any) -> str:
    """Return a concrete provider ID. Never infer one from a display label or an alias."""
    return value if isinstance(value, str) and _VERSIONED.fullmatch(value) else ""


def _label(value: str) -> str:
    match = _VERSIONED.fullmatch(value)
    if not match:
        return "Claude " + value.title() if value in _ALIASES else value
    family, major, minor = match.groups()
    return f"Claude {family.title()} {major}" + (f".{minor}" if minor else "")


def cli_version(value: Any) -> str:
    return (compat.rate("claude", value).version or "") if isinstance(value, str) else ""


def needs_version_check(model: str) -> bool:
    return model in _MIN_CLI


def required_upgrade(model: str, version: str) -> str:
    if not version:
        return ""
    minimum = _MIN_CLI.get(model)
    if minimum and compat.parse_version(version) < compat.parse_version(minimum):
        return minimum
    if not compat.rate("claude", version).startable:
        return compat.bundled_min_versions()["claude"]
    return ""


def _read_initialize(raw: bytes) -> Dict[str, Any]:
    # A newly started CLI may interleave system notifications with the control response.
    if len(raw) > 1024 * 1024:
        return {}
    for line in raw.splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        if not isinstance(record, dict) or record.get("type") != "control_response":
            continue
        result = record.get("response")
        if not isinstance(result, dict) or result.get("request_id") != "catalog":
            continue
        data = result.get("response")
        return data if result.get("subtype") == "success" and isinstance(data, dict) else {}
    return {}


def discover(binary: str, popen: Callable[..., Any]) -> Dict[str, Any]:
    """List SDK models in an empty directory, with no project, tool, MCP, hook or prompt input."""
    argv = [binary, "-p", "--verbose", "--input-format", "stream-json", "--output-format", "stream-json",
            "--no-session-persistence", "--strict-mcp-config", "--tools", "", "--disable-slash-commands",
            "--setting-sources", "user", "--settings", '{"disableAllHooks":true}']
    try:
        with tempfile.TemporaryDirectory(prefix="concile-claude-") as cwd:
            proc = popen(argv, cwd=cwd, env=child_seat_env("claude"), stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **popen_group_kwargs())
            try:
                remember_process_group(proc)
                raw, _ = proc.communicate(_REQUEST, timeout=_TIMEOUT)
                if proc.returncode == 0:
                    return _read_initialize(raw)
            finally:
                terminate_tree(proc, grace=0.25, wait=True)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stdin:
                    proc.stdin.close()
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError) as exc:
        # Never log SDK payloads (the response also contains account and filesystem details).
        logger.debug("Claude model discovery unavailable (%s)", type(exc).__name__)
    return {}


def _efforts(item: Dict[str, Any]) -> List[str]:
    levels = item.get("supportedEffortLevels")
    if item.get("supportsEffort") is False:
        return []
    if isinstance(levels, list):
        return [e for e in CLAUDE_EFFORTS if e in levels]
    return list(CLAUDE_EFFORTS) if item.get("supportsEffort") is True else []


def catalog(data: Dict[str, Any], configured: str, *,
            read_version: Optional[Callable[[], str]] = None) -> Tuple[List[Dict[str, Any]], str]:
    """Keep CLI selection values distinct from their current resolutions. Retain only public fields."""
    version = cli_version(data.get("claude_code_version"))
    if not version and read_version is not None:
        version = cli_version(read_version())
    models: Dict[str, Dict[str, Any]] = {}

    def add(value: str, resolved: str, efforts: List[str], listed: bool) -> None:
        default = "medium" if value == "haiku" else "high"
        entry = {
            "id": value, "displayName": _label(resolved or value),
            "selection": "alias" if value in _ALIASES else ("pinned" if versioned_id(value) else "custom"),
            "verification": "listed" if listed and version else "unverified",
            "efforts": efforts, "defaultEffort": default if default in efforts else next(iter(efforts), "default"),
        }
        if resolved:
            entry["resolvedModel"] = resolved
        if version:
            entry["cliVersion"] = version
            minimum = required_upgrade(resolved or value, version)
            if minimum:
                entry.update(verification="incompatible", minCliVersion=minimum)
        models[value] = entry

    items = data.get("models")
    # Conflicting entries are not evidence of a stable mapping. An explicit entry also
    # takes precedence over a pin inferred from an alias's resolvedModel.
    entries: Dict[str, Dict[str, Any]] = {}
    ambiguous = set()
    if isinstance(items, list):
        for item in items[:128]:
            if not isinstance(item, dict):
                continue
            value = item.get("value")
            if value not in _ALIASES and not versioned_id(value):
                continue
            if value in entries and entries[value] != item:
                ambiguous.add(value)
            entries[value] = item
    for value, item in entries.items():
        if value in ambiguous:
            continue
        resolved = versioned_id(item.get("resolvedModel"))
        if value in _ALIASES:
            add(value, resolved, _efforts(item), True)
            if resolved and resolved not in entries:
                add(resolved, resolved, _efforts(item), True)
        elif not item.get("resolvedModel") or resolved == value:
            add(value, value, _efforts(item), True)
    if not models:
        for alias in _ALIASES:
            add(alias, "", list(CLAUDE_EFFORTS[:3] if alias == "haiku" else CLAUDE_EFFORTS), False)
    try:
        custom = validate_cli_token(configured, "model")
    except ValueError:
        custom = None
    if custom and custom.lower() not in models:
        add(custom, "", list(CLAUDE_EFFORTS), False)
    order = [custom, *_ALIASES, *models]
    return [models[key] for key in dict.fromkeys(order) if key in models], version or ""
