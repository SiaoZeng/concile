"""JSON-RPC 2.0 envelope helpers and error codes shared by the MCP server, worker and proxy."""

from __future__ import annotations

from typing import Any, Dict, Optional

JSONRPC_VERSION = "2.0"

# Standard JSON-RPC 2.0 codes.
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

# MCP-specific codes.
RESOURCE_NOT_FOUND = -32002  # MCP spec: unknown resource URI in resources/read

# Concile worker transport codes (private UDS protocol).
WORKER_INCOMPATIBLE_DATA_DIR = -32010
WORKER_INCOMPATIBLE_PROTOCOL = -32011
WORKER_CONTROL_FAILED = -32020

Message = Dict[str, Any]


def ok(msg_id: Any, result: Any) -> Message:
    """Build a JSON-RPC success response."""
    return {"jsonrpc": JSONRPC_VERSION, "id": msg_id, "result": result}


def err(msg_id: Any, code: int, message: str, data: Optional[Any] = None) -> Message:
    """Build a JSON-RPC error response."""
    error: Dict[str, Any] = {"code": int(code), "message": str(message)}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": JSONRPC_VERSION, "id": msg_id, "error": error}


def is_request(msg: Message) -> bool:
    """A request carries both ``method`` and ``id``."""
    return isinstance(msg.get("method"), str) and "id" in msg


def is_notification(msg: Message) -> bool:
    """A notification carries ``method`` but no ``id``."""
    return isinstance(msg.get("method"), str) and "id" not in msg


def is_response(msg: Message) -> bool:
    """A response (from the peer) carries ``id`` plus ``result`` or ``error`` and no ``method``."""
    return "method" not in msg and "id" in msg and ("result" in msg or "error" in msg)
