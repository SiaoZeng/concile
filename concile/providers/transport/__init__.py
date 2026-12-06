"""Shared provider transports (plan v1.1 task 3C, pattern M4).

`rpc_connection.JsonRpcConnection` is the one JSON-line RPC client over a child process' stdio that
the Codex, Pi and ACP adapters build on instead of three hand-rolled reader/writer/pending tables.
The module is named `rpc_connection` (not `jsonrpc`) so it never shadows `concile/jsonrpc.py`, whose
envelope helpers and error codes it reuses.
"""

from concile.providers.transport.rpc_connection import (
    CONNECTION_CLOSED,
    DEFAULT_LANE,
    DEFERRED,
    OVERLOADED,
    Inbound,
    JsonRpcCodec,
    JsonRpcConnection,
    Notification,
    PendingRequest,
    RpcCancelled,
    RpcConnectionClosed,
    RpcError,
    RpcHandlerError,
    RpcRemoteError,
    RpcTimeout,
    ServerRequest,
)

__all__ = [
    "CONNECTION_CLOSED",
    "DEFAULT_LANE",
    "DEFERRED",
    "OVERLOADED",
    "Inbound",
    "JsonRpcCodec",
    "JsonRpcConnection",
    "Notification",
    "PendingRequest",
    "RpcCancelled",
    "RpcConnectionClosed",
    "RpcError",
    "RpcHandlerError",
    "RpcRemoteError",
    "RpcTimeout",
    "ServerRequest",
]
