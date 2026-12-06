"""Opt-in ACP process-restart acceptance probe. Run from a configured provider account."""

from __future__ import annotations

import argparse
import json
import re
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from concile.providers.acp.adapter import AcpAdapter, AcpRpcError, find_acp_command
from concile.providers.drivers import ACP_FLAVORS


def error_category(message: str) -> str:
    """Report predefined categories only. Provider diagnostics can include account data."""
    lowered = message.casefold()
    for label, patterns in (
        ("quota_or_rate_limit", ("resource exhausted", "resource_exhausted", "rate limit", "quota", "429")),
        ("auth_required", ("unauthenticated", "not authenticated", "not logged in", "authentication required", "401", "login required", "no api key", "no credentials", "unauthorized")),
        ("permission_denied", ("permission denied", "permission_denied", "403", "forbidden")),
        ("unknown_model", ("modelnotfound", "model not found", "unknown model")),
        ("provider_unavailable", ("unavailable", "502", "503", "504", "bad gateway")),
        ("disconnect", ("connection closed", "connection reset", "broken pipe")),
        ("deadline", ("timeout", "timed out", "deadline")),
        ("resume_unsupported", ("does not advertise", "method-not-found")),
        ("missing_session", ("session not found", "session does not exist")),
    ):
        if any(key in lowered for key in patterns):
            return label
    return "provider_error"


def check_route_auth(provider: str, binary: str, turns: list) -> tuple:
    """Require evidence for the actual route. A vendor may also serve public models."""
    if provider == "agy_acp":
        with tempfile.TemporaryDirectory(prefix="concile-acp-no-account-") as fresh:
            root = Path(fresh)
            client = AcpAdapter(provider, env={
                "HOME": fresh, "XDG_CONFIG_HOME": str(root / "config"),
                "XDG_DATA_HOME": str(root / "data"), "XDG_CACHE_HOME": str(root / "cache"),
            })
            try:
                client.connect(access_mode="full-access", cwd=fresh, timeout=20)
                client._client._request("session/new", {"cwd": fresh, "mcpServers": []}, timeout=20)
            except AcpRpcError as exc:
                if exc.method == "session/new" and exc.code == -32000:
                    return True, "fresh_profile_auth_required"
            finally:
                client.close()
        return False, "missing_auth_control"
    if provider == "hermes_acp" and all((t["model"] or "").startswith("openai-codex:") for t in turns):
        status = subprocess.run([binary, "auth", "status", "openai-codex"], capture_output=True, timeout=20)
        if status.returncode == 0 and "logged in" in status.stdout.decode(errors="replace").lower():
            return True, "confirmed_codex_route_and_hermes_login"
    if provider == "opencode":
        status = subprocess.run([binary, "auth", "list", "--format", "json"], capture_output=True, timeout=20)
        if status.returncode == 0 and json.loads(status.stdout) == []:
            return False, "no_registered_opencode_account"
    return False, "no_independent_auth_evidence"


def run_probe(provider: str, model: str | None = None, *, client_env=None, route_check=check_route_auth) -> dict:
    result = {"provider": provider, "authenticated_restart": False, "restart_recall": False, "phase": "discovery", "turns": []}
    command = find_acp_command(provider)
    if not command:
        return dict(result, failure="binary_not_found")
    version_args = [command[0], "acp", "--version"] if provider == "hermes_acp" else [command[0], "--version"]
    completed = subprocess.run(version_args, capture_output=True, timeout=15)
    version = re.search(r'(?<![0-9])\d+\.\d+\.\d+(?:\+[A-Za-z0-9.]+)?', (completed.stdout + completed.stderr).decode(errors="replace"))
    result["cli_version"] = version.group(0) if version else None
    marker = "conifer-" + secrets.token_hex(7)
    prompts = [
        f"Memorize this synthetic test word exactly: {marker}. Reply only with READY. Do not use tools or files.",
        "What exact synthetic test word did I ask you to memorize in the previous message? Reply only with that word. Do not use tools or files.",
    ]
    previous = None
    session = None
    with tempfile.TemporaryDirectory(prefix="concile-acp-restart-") as workspace:
        for n, prompt in enumerate(prompts):
            adapter = AcpAdapter(provider, env=client_env)
            try:
                result["phase"] = f"initialize_{n + 1}"
                caps = adapter.connect(access_mode="full-access", cwd=workspace, timeout=25)
                agent_version = str(caps.get("agent_info", {}).get("version") or "")
                result["acp_agent_version"] = agent_version if re.fullmatch(r"[0-9][0-9A-Za-z.+-]{0,40}", agent_version) else None
                result["advertises_load"] = caps["supports_load_session"]
                result["advertises_resume"] = caps["supports_resume_session"]
                proc = adapter._client._proc
                if n:
                    result["distinct_process"] = previous.poll() is not None and proc.pid != previous.pid
                    if not result["distinct_process"]:
                        return dict(result, failure="process_identity")
                result["phase"] = f"prompt_{n + 1}"
                out = adapter.run_turn(
                    prompt, workspace_path=workspace, session_id=session, strict_resume=bool(n),
                    model=model, access_mode="full-access", timeout=90, idle_timeout=60,
                )
                response = out.get("response", "").strip()
                matched = response == ("READY" if not n else marker)
                model_id = str(out.get("model") or "")
                usage = {key: val for key, val in (out.get("usage") or {}).items()
                         if key in {"inputTokens", "outputTokens", "totalTokens", "input_tokens", "output_tokens", "total_tokens"}
                         and type(val) is int}
                result["turns"].append({
                    "model": model_id if re.fullmatch(r"(?:openai-codex:gpt-|gemini-|opencode/)[a-z0-9.-]{1,65}|livebench/selected", model_id) else None,
                    "exact_match": matched, "tool_calls": len(out.get("tool_calls") or []), "usage": usage,
                    "end_turn": out.get("stop_reason") == "end_turn",
                })
                if not matched or out.get("tool_calls") or out.get("stop_reason") != "end_turn":
                    return dict(result, failure=error_category(response) if not matched else "unexpected_tool_or_stop")
                if n:
                    result["same_session"] = out["thread_id"] == session and not out["session_recreated"]
                    if not result["same_session"]:
                        return dict(result, failure="session_identity")
                else:
                    session = out["thread_id"]
                    if not session:
                        return dict(result, failure="missing_session_id")
                previous = proc
            except Exception as exc:
                message = str(exc) + " " + adapter._client.stderr_tail()
                result["error_type"] = type(exc).__name__
                if hasattr(exc, "code"):
                    result["rpc_code"] = exc.code
                return dict(result, failure=error_category(message))
            finally:
                adapter.close()
    result.update(restart_recall=True, phase="route_auth")
    try:
        confirmed, reason = route_check(provider, command[0], result["turns"])
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
        confirmed, reason = False, "cannot_verify_route_auth"
    return dict(result, authenticated_restart=confirmed, phase="complete", auth_evidence=reason)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=sorted(f.adapter_id for f in ACP_FLAVORS.values() if f.adapter_id and f.command))
    parser.add_argument("--model")
    options = parser.parse_args()
    outcome = run_probe(options.provider, options.model)
    print(json.dumps(outcome, sort_keys=True))
    raise SystemExit(0 if outcome["authenticated_restart"] else 2 if outcome["restart_recall"] else 1)
