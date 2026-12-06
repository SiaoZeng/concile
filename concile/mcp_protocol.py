"""MCP protocol surface of the Concile server: versions, capabilities, tools and the UI resource.

Kept free of orchestration logic so the stdio proxy, the worker and the anti-recursion child
stub all share one definition of what Concile advertises (SEP-1865 MCP Apps + Antigravity
entrypoint extension).
"""

from __future__ import annotations

from typing import Any, Dict, List, Sequence

from concile import __version__
from concile.providers.drivers import DRIVER_SPECS
from concile.server_dispatch import DISPATCH_ACTIONS, _MAX_WORKFLOW_WAIT_SECONDS

SERVER_NAME = "concile"
SERVER_TITLE = "Concile"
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
        "serverInfo": {"name": SERVER_NAME, "title": SERVER_TITLE, "version": __version__},
    }
    if tools_enabled:
        result["instructions"] = SERVER_INSTRUCTIONS
    return result


_APP_ONLY: Dict[str, Any] = {"ui": {"visibility": ["app"]}}
_OBJECT_OUTPUT: Dict[str, Any] = {"type": "object"}

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "concile_open",
        "title": "Concile",
        "description": (
            "Open the Concile multi-provider group chat (Antigravity, Codex, Claude Code, Pi, OpenCode/ACP, "
            "Hermes) for a local workspace as an interactive app."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "room_id": {"type": "string", "description": "Existing Concile room to open."},
                "workspace": {"type": "string", "description": "Absolute path of the local project directory."},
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
            "ui": {"resourceUri": APP_URI},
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
                "known_version": {"type": "string"},
                "wait_ms": {"type": "integer"},
                "known_rooms_hash": {"type": "string"},
                "known_runs_hash": {"type": "string"},
                "compact": {"type": "boolean"},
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
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": DISPATCH_ACTIONS},
                "room_id": {"type": "string"},
                "title": {"type": "string"},
                "workspace": {"type": "string"},
                "layout": {"type": "string", "enum": ["stream", "split"]},
                "access_mode": {"type": "string", "enum": ["read-only", "workspace-edit", "full-access", "turbo"]},
                "serial_writers": {"type": "boolean"},
                "mcp_profile": {"type": "string", "enum": ["lean", "full"]},
                "auto_mode": {"type": "string", "enum": ["off", "consensus", "complete"]},
                "auto_max_rounds": {"type": "integer", "minimum": 1, "maximum": 50},
                "auto_compact": {"type": "boolean"},
                "locale": {"type": "string"},
                "pinned": {"type": "boolean"},
                "unread": {"type": "boolean"},
                "archived": {"type": "boolean"},
                "copy_mode": {"type": "string", "enum": ["markdown", "last_round", "room_id", "workspace"]},
                "prompt": {"type": "string"},
                "targets": {"type": "array", "items": {"type": "string"}},
                "seat_handle": {"type": "string"},
                "run_id": {"type": "string"},
                "expected_turn_id": {"type": "string"},
                "client_request_id": {"type": "string"},
                "interaction_id": {"type": "string"},
                "decision": {"type": "string"},
                "resume_now": {"type": "boolean"},
                "answers": {"type": "object"},
                "text": {"type": "string"},
                "expected_goal_revision": {"type": "integer"},
                "expected_attempt_id": {"type": "string"},
                "expected_workspace_anchor_hash": {"type": "string"},
                "expected_policy_hash": {"type": "string"},
                "expected_provider_request_id": {"type": "string"},
                "seat_configs": {"type": "array", "items": {"type": "object"}},
                "filename": {"type": "string"},
                "mime_type": {"type": "string"},
                "base64_data": {"type": "string"},
                "file_path": {"type": "string"},
                "attachment_id": {"type": "string"},
                "attachment_ids": {"type": "array", "items": {"type": "string"}},
                "subaction": {"type": "string"},
                "payload": {"type": "object"},
                # `instance_action` (subaction list | save | delete | enable): provider instances.
                "instance_id": {"type": "string", "pattern": "^[a-z0-9][a-z0-9_-]{0,47}$"},
                "driver": {"type": "string", "enum": sorted(DRIVER_SPECS)},
                "label": {"type": "string", "maxLength": 60},
                "config": {"type": "object"},
                "env": {
                    "type": "array",
                    "maxItems": 64,
                    "description": "Env overlay; secret-like names, and literal values that look like a secret, must use "
                                   "`ref` (env:NAME or keychain:SERVICE:ACCOUNT).",
                    "items": {
                        "type": "object",
                        "properties": {"name": {"type": "string"}, "value": {"type": "string"}, "ref": {"type": "string"}},
                        "required": ["name"],
                        "additionalProperties": False,
                    },
                },
                "enabled": {"type": "boolean"},
                "wait_seconds": {
                    "type": "integer",
                    "description": f"Wait up to {_MAX_WORKFLOW_WAIT_SECONDS} seconds for a started, resumed or verifying workflow.",
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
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
    "title": "Concile Multi-Provider Chat",
    "description": "Full-page multi-provider group chat (MCP App).",
    "mimeType": MIME_MCP_APP,
    "_meta": {"ui": {"prefersBorder": False}},
}
