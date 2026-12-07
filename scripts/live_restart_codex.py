"""Opt-in authenticated cold restart of the production Codex stdio transport."""

from __future__ import annotations

import json
import re
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from concile.codex_adapter import CodexAppServerClient, find_codex_bin


def run_probe() -> dict:
    binary = find_codex_bin()
    if not binary:
        return {"passed": False, "failure": "missing_cli"}
    version = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=10)
    match = re.search(r"\b\d+\.\d+\.\d+\b", version.stdout)
    result = {"passed": False, "version": match.group() if match else None, "turns": []}
    marker = secrets.token_hex(12)
    prompts = [
        f"Remember the synthetic code {marker}. Reply only READY. Do not use any tools.",
        "Return only the exact synthetic code from my previous message. Do not use any tools.",
    ]
    thread_id = None
    previous_process = None
    with tempfile.TemporaryDirectory(prefix="concile-codex-cold-") as workspace:
        for index, prompt in enumerate(prompts):
            client = CodexAppServerClient(binary)
            try:
                if client.connect() != "codex_app_server_stdio":
                    return dict(result, failure="expected_independent_stdio_process")
                # The process lives in the client's `JsonRpcConnection` (task 3D); `process` is its Popen.
                process = client._live_connection().process
                if index:
                    result["distinct_process"] = previous_process.poll() is not None and process.pid != previous_process.pid
                    if not result["distinct_process"]:
                        return dict(result, failure="process_not_restarted")
                account = client._request("account/read", {"refreshToken": False}, timeout=15).get("account")
                account_type = account.get("type") if isinstance(account, dict) else None
                if account_type not in ("chatgpt", "apiKey", "amazonBedrock"):
                    return dict(result, failure="account_unconfirmed")
                types = []
                out = client.run_turn(
                    prompt, thread_id=thread_id, workspace_path=workspace, effort="low",
                    sandbox="danger-full-access", timeout=90, idle_timeout=45, on_status=types.append,
                )
                exact = out.get("response", "").strip() == ("READY" if index == 0 else marker)
                forbidden = any(s in {"Codex: commandExecution", "Codex: mcpToolCall", "Codex: fileChange",
                                      "Codex: webSearch", "Codex: dynamicToolCall"} for s in types)
                result["turns"].append({"account_type": account_type, "exact_reply": exact,
                                        "model": out.get("model"), "used_tools": forbidden})
                if not exact or forbidden or not out.get("thread_id"):
                    return dict(result, failure="unverified_response")
                if index and thread_id != out["thread_id"]:
                    return dict(result, failure="session_recreated")
                thread_id = out["thread_id"]
                previous_process = process
            except Exception as exc:
                # Provider exceptions can contain user or account information.
                return dict(result, failure=type(exc).__name__, failed_turn=index + 1)
            finally:
                client.close()
    return dict(result, passed=True, same_session=True)


if __name__ == "__main__":
    outcome = run_probe()
    print(json.dumps(outcome, sort_keys=True))
    raise SystemExit(0 if outcome["passed"] else 1)
