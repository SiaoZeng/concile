"""MCP protocol surface of the Concile server: versions, capabilities, tools and the UI resource.

Kept free of orchestration logic so the stdio proxy, the worker and the anti-recursion child
stub all share one definition of what Concile advertises (MCP Apps and host extensions).
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any, Dict, List, Sequence

from concile import __version__
from concile.dispatch_models import dispatch_input_schema

SERVER_NAME = "concile"
SERVER_TITLE = "Concile"
_LOGO = base64.b64encode(Path(__file__).with_name("logo.svg").read_bytes()).decode("ascii")
_ICONS = [{"src": f"data:image/svg+xml;base64,{_LOGO}", "mimeType": "image/svg+xml", "sizes": ["any"]}]
APP_URI = "ui://concile/app.html"
MIME_MCP_APP = "text/html;profile=mcp-app"

# Newest first. `structuredContent`, `outputSchema`, tool `title` and `_meta` require >= 2025-06-18;
# older clients simply ignore the additional fields.
SUPPORTED_PROTOCOL_VERSIONS: Sequence[str] = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
LATEST_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]

SERVER_INSTRUCTIONS = (
    "Concile opens a multi-provider AI group chat (Antigravity, Codex, Claude Code, Pi, OpenCode/ACP, "
    "Hermes) as an interactive MCP App. Call `concile_open` (optionally with `workspace` = absolute "
    "project path, or `room_id`) to show it. All other Concile tools are app-only and are driven by "
    "the UI; do not simulate other providers' answers in text."
)


def negotiate_protocol_version(requested: Any) -> str:
    """Echo a supported client version, otherwise answer with the latest version we speak."""
    req = str(requested or "").strip()
    return req if req in SUPPORTED_PROTOCOL_VERSIONS else LATEST_PROTOCOL_VERSION


def initialize_result(params: Dict[str, Any], *, tools_enabled: bool = True) -> Dict[str, Any]:
    """`initialize` result shared by the real server and the passive child-seat stub."""
    capabilities: Dict[str, Any] = {"tools": {"listChanged": False}}
    if tools_enabled:
        capabilities["resources"] = {"subscribe": False, "listChanged": False}
    result: Dict[str, Any] = {
        "protocolVersion": negotiate_protocol_version(params.get("protocolVersion")),
        "capabilities": capabilities,
        "serverInfo": {"name": SERVER_NAME, "title": SERVER_TITLE, "version": __version__, "icons": _ICONS},
    }
    if tools_enabled:
        result["instructions"] = SERVER_INSTRUCTIONS
    return result


_APP_ONLY: Dict[str, Any] = {"ui": {"visibility": ["app"]}}
_OBJECT_OUTPUT: Dict[str, Any] = {"type": "object"}
# The MCP Apps draft and OpenAI extension use the same launch contract.
_ENTRYPOINTS = [{"type": "global"}, {"type": "thread"}]

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "concile_open",
        "icons": _ICONS,
        "title": "Concile",
        "description": (
            "Open the Concile multi-provider group chat (Antigravity, Codex, Claude Code, Pi, OpenCode/ACP, "
            "Hermes) for a local workspace as an interactive app."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "room_id": {"type": "string", "description": "Existing Concile room to open."},
                "workspace": {"type": "string", "description": (
                    "Absolute project directory. Alone, resume its latest active room or start a new one. "
                    "With room_id, change that room's workspace."
                )},
            },
            "additionalProperties": False,
        },
        "outputSchema": _OBJECT_OUTPUT,
        "annotations": {
            "title": "Open Concile",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "_meta": {
            "ui": {"resourceUri": APP_URI, "entrypoints": _ENTRYPOINTS},
            "openai/ui": {"entrypoints": _ENTRYPOINTS},
            "openai/outputTemplate": APP_URI,
            "openai/widgetAccessible": True,
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {"type": "global", "title": "Concile"},
                    {"type": "aux_pane", "title": "Concile"},
                ]
            },
        },
    },
    {
        "name": "concile_app_state",
        "title": "Concile UI State",
        "description": "App-only live snapshot (full or incremental via after_seq) of rooms, provider configs, events, and streaming runs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "room_id": {"type": "string"},
                "event_limit": {"type": "integer"},
                "after_seq": {"type": "integer"},
                "work_page": {"type": "integer", "minimum": 0, "description": "Archive record offset."},
                "work_chunk": {"type": "integer", "minimum": 0, "description": "Oversized record fragment index."},
                "known_version": {"type": "string"},
                "wait_ms": {"type": "integer"},
                "known_rooms_hash": {"type": "string"},
                "known_runs_hash": {"type": "string"},
                "compact": {"type": "boolean", "description": (
                    "With room_id, return sidebar summaries for other rooms. The selected room remains complete."
                )},
            },
            "additionalProperties": False,
        },
        "outputSchema": _OBJECT_OUTPUT,
        "annotations": {"readOnlyHint": True, "idempotentHint": True, "openWorldHint": False},
        "_meta": _APP_ONLY,
    },
    {
        "name": "concile_app_catalog",
        "title": "Concile Provider Catalog",
        "description": "App-only catalog of live models, thinking efforts, access modes, provider instances "
                       "(status, reason code, config, env references) with the drivers' config schemas, and local "
                       "project workspaces.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "force_refresh": {"type": "boolean"},
                "locale": {"type": "string"},
                "room_id": {"type": "string"},
                "compact": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "outputSchema": _OBJECT_OUTPUT,
        "annotations": {"readOnlyHint": True, "idempotentHint": True, "openWorldHint": False},
        "_meta": _APP_ONLY,
    },
    {
        "name": "concile_app_dispatch",
        "title": "Concile UI Action",
        "description": "App-only endpoint for sending group/@mention chat messages, updating provider/model/thinking/workspace settings, and room management.",
        # Derived from the request dataclasses the server parses every dispatch into (one source, plan 4E).
        "inputSchema": dispatch_input_schema(),
        "outputSchema": _OBJECT_OUTPUT,
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "_meta": _APP_ONLY,
    },
]

UI_RESOURCE: Dict[str, Any] = {
    "uri": APP_URI,
    "name": "concile-app",
    "icons": _ICONS,
    "title": "Concile Multi-Provider Chat",
    "description": "Full-page multi-provider group chat (MCP App).",
    "mimeType": MIME_MCP_APP,
    "_meta": {
        # Claude can open the side panel. Keep model calls inline on OpenAI hosts,
        # which already render global and thread entrypoints fullscreen.
        "ui": {"prefersBorder": False, "preferredDisplayMode": "fullscreen"},
        "openai/ui": {"availableDisplayModes": ["inline", "fullscreen"], "preferredDisplayMode": "inline"},
    },
}
