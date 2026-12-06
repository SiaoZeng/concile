"""Codex access policy: Concile access modes -> `codex app-server` / `codex exec` sandbox (task 3D).

Moved out of `concile/codex_adapter.py` (G-arch); the adapter and the registry import it from here.
"""

from __future__ import annotations

from typing import Any, Dict

from concile.providers.codex.cli import Msg

_FULL_ACCESS = ("full-access", "turbo", "danger-full-access")


def map_access_to_sandbox(access_mode: str) -> str:
    norm = (access_mode or "read-only").strip().lower()
    if norm == "read-only":
        return "read-only"
    if norm in _FULL_ACCESS:
        return "danger-full-access"
    return "workspace-write"


def resolve_codex_access_policy(access_mode: str, *, approval_bridge_enabled: bool = True) -> Dict[str, Any]:
    """Return configured vs. effective access policy for Codex (`codex app-server` / `exec`).

    Honest transport audit (`codex-cli 0.171.0`, I11 Recheck & C.1):
    - `sandbox="read-only"` enforces OS read-only filesystem sandboxing (`blocks_file_writes=True`),
      but STILL permits read-only sandboxed shell commands (`blocks_shell=False`) and does NOT
      disable external/plugin MCP servers loaded by `codex app-server` outside the OS sandbox
      (`blocks_mcp_mutations=False`). Per Spec v2 P0-A3 / D3, strict `read-only` MUST block file,
      shell, code-exec, and mutating MCP paths; because Codex cannot prove that today, `read-only`
      is honestly reported as `unavailable` and blocked before dispatch/resume/fallback.
    - `workspace-edit` cannot constrain external MCP tools loaded outside the workspace sandbox.
    """
    norm = (access_mode or "read-only").strip().lower()
    if norm == "read-only":
        return {
            "configured_access_mode": "read-only",
            "effective_access_mode": "unavailable",
            "enforceable": False,
            "blocked": True,
            "enforcement": "codex_sandbox_read_only_fs_only",
            "blocks_file_writes": True,
            "blocks_shell": False,
            "blocks_mcp_mutations": False,
            "approval_bridged": False,
            "reason_key": Msg.READ_ONLY_UNAVAILABLE,
        }
    if norm in _FULL_ACCESS:
        return {
            "configured_access_mode": norm,
            "effective_access_mode": "full-access",
            "enforceable": True,
            "blocked": False,
            "enforcement": "codex_sandbox_danger_full_access",
            "blocks_file_writes": False,
            "blocks_shell": False,
            "blocks_mcp_mutations": False,
            "approval_bridged": False,
            "reason_key": "",
        }
    return {
        "configured_access_mode": norm,
        "effective_access_mode": "unavailable",
        "enforceable": False,
        "blocked": True,
        "enforcement": "codex_workspace_mcp_unconfined",
        "blocks_file_writes": False,
        "blocks_shell": False,
        "blocks_mcp_mutations": False,
        "approval_bridged": bool(approval_bridge_enabled),
        "reason_key": Msg.WORKSPACE_UNAVAILABLE,
    }
