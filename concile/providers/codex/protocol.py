"""Codex app-server protocol checks against the digest generated from the installed CLI (task 3D, pattern M6).

`_generated/app_server_protocol.py` is produced by `scripts/gen_codex_protocol.py` from
`codex app-server generate-json-schema`. At runtime the client only does what M6 asks for: a required-field
check of every request it sends and a one-time warning per unknown method (in either direction). Nothing is
rejected locally: the app-server stays the authority, a drifted CLI version only produces log lines.
"""

from __future__ import annotations

import threading
from typing import Any, FrozenSet, List, Mapping, Set, Tuple

from concile.log import get_logger
from concile.providers.codex._generated import app_server_protocol as schema

logger = get_logger(__name__)

CODEX_VERSION: str = schema.CODEX_VERSION
CLIENT_REQUESTS: FrozenSet[str] = schema.CLIENT_REQUESTS
CLIENT_NOTIFICATIONS: FrozenSet[str] = schema.CLIENT_NOTIFICATIONS
SERVER_REQUESTS: FrozenSet[str] = schema.SERVER_REQUESTS
SERVER_NOTIFICATIONS: FrozenSet[str] = schema.SERVER_NOTIFICATIONS
ALL_METHODS: FrozenSet[str] = CLIENT_REQUESTS | CLIENT_NOTIFICATIONS | SERVER_REQUESTS | SERVER_NOTIFICATIONS
TURN_STATUSES: Tuple[str, ...] = schema.TURN_STATUSES
GOAL_STATUSES: Tuple[str, ...] = schema.GOAL_STATUSES
THREAD_ITEM_TYPES: Tuple[str, ...] = schema.THREAD_ITEM_TYPES
ERROR_INFOS: Tuple[str, ...] = schema.ERROR_INFOS

# `codexErrorInfo` values that mean the account hit a quota or rate limit (`ProviderFailure.cls == "usage_limit"`).
SPEND_LIMIT_ERROR_INFOS: FrozenSet[str] = frozenset({
    "apiKeySpendLimitExceeded", "projectSpendLimitExceeded", "organizationSpendLimitExceeded",
    "gatewaySpendLimitExceeded",
})
USAGE_LIMIT_ERROR_INFOS: FrozenSet[str] = SPEND_LIMIT_ERROR_INFOS | {"usageLimitExceeded", "rateLimitExceeded"}

_warned: Set[Tuple[str, str]] = set()
_warned_lock = threading.Lock()


def request_problems(method: str, params: Any) -> List[str]:
    """Schema problems of an outgoing client request (empty when the request matches the digest)."""
    if method not in CLIENT_REQUESTS:
        return [f"unknown client request `{method}`"]
    shape = schema.CLIENT_REQUESTS_PARAMS.get(method)
    if shape is None:
        return [f"client request `{method}` has no parameter shape in the digest (regenerate it)"]
    required, properties = shape
    fields = params if isinstance(params, Mapping) else {}
    problems = [f"`{method}` misses required param `{name}`" for name in required if name not in fields]
    problems.extend(f"`{method}` sends unknown param `{name}`" for name in sorted(fields) if name not in properties)
    return problems


def _warn_once(key: Tuple[str, str], message: str, *args: Any) -> None:
    with _warned_lock:
        if key in _warned:
            return
        _warned.add(key)
    logger.warning(message, *args)


def check_request(method: str, params: Any) -> None:
    """Warn once per problem when a request does not match the protocol of the installed CLI."""
    for problem in request_problems(method, params):
        _warn_once(("request", problem), "codex protocol (%s): %s", CODEX_VERSION, problem)


def check_inbound(method: str, *, request: bool) -> None:
    """Warn once about an inbound method the installed CLI's protocol does not define."""
    known = SERVER_REQUESTS if request else SERVER_NOTIFICATIONS
    if method not in known:
        kind = "server request" if request else "notification"
        _warn_once(("inbound", method[:120]), "codex protocol (%s): unknown %s `%s`", CODEX_VERSION, kind, method[:120])
