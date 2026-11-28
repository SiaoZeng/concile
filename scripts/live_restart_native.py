"""Authenticated process-restart canary for the native Claude and Antigravity adapters.

Run with `python3 scripts/live_restart_native.py {claude,antigravity}`. Uses
the selected CLI's existing login and sends only synthetic text. The temporary
launcher records the model process PID and execs the installed CLI unchanged.
For a Claude Code run on the configured Hermes Messages backend, pass
`claude --hermes-messages`. The backend credential stays within that origin.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import logging
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from concile.agy_adapter import AgyAdapter
from concile.claude_adapter import ClaudeCodeAdapter


def process_ended(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def failure_category(exc):
    message = (str(exc) + " " + str(getattr(exc, "partial_text", ""))).lower()
    if "400" in message and "effort" in message and ("unexpected" in message or "not supported" in message):
        return "unsupported_effort_parameter"
    if any(word in message for word in ("authentica", "log in", "not logged in", "please run /login",
                                        "api key", "not authenticated", "please sign in")):
        return "authentication_unavailable"
    if any(word in message for word in ("quota", "resource_exhausted", "rate limit", "429")):
        return "provider_limit"
    if any(word in message for word in ("timeout", "timed out", "time limit")):
        return "timeout"
    return type(exc).__name__


def agy_auth_control(binary, model, root):
    profile = root / "unused-profile"
    profile.mkdir()
    env = {key: os.environ[key] for key in ("PATH", "TMPDIR", "LANG", "LC_ALL", "SHELL") if key in os.environ}
    env.update(HOME=str(profile), XDG_CONFIG_HOME=str(profile / "config"),
               XDG_CACHE_HOME=str(profile / "cache"), XDG_DATA_HOME=str(profile / "data"))
    try:
        result = subprocess.run([binary, "--model", model, "--effort", "low", "--output-format", "stream-json",
                                 "--disable-slash-commands", "--print-timeout", "20s",
                                 "--print=Reply only CONTROL using no tools."], env=env, cwd=root / "workspace",
                                stdin=subprocess.DEVNULL, text=True, capture_output=True, timeout=30)
        output = result.stdout + result.stderr
        status = result.returncode
    except subprocess.TimeoutExpired as exc:
        output = ((exc.stdout or b"") + (exc.stderr or b"")).decode(errors="replace")
        status = None
    prompted = "authentication required" in output.lower() and "log in" in output.lower()
    return {"login_prompt": prompted, "exit_code": status, "timed_out": status is None}


def configured_messages_check(root):
    """Use the installed Hermes runtime's normal provider resolution, including auth."""
    hermes_root = Path.home() / ".hermes" / "hermes-agent"
    if hermes_root.is_dir():
        sys.path.insert(0, str(hermes_root))
    logging.disable(logging.CRITICAL)
    with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
        import hermes_bootstrap  # noqa: F401  (activates the Hermes runtime)
        import httpx
        from agent.auxiliary_client import resolve_provider_client
        from hermes_cli.config import load_config
        from hermes_cli.env_loader import load_hermes_dotenv
        load_hermes_dotenv()
        setting = load_config()["model"]
        client, model = resolve_provider_client("custom:" + setting["provider"], model=setting["default"])
    url = urlsplit(str(client.base_url))
    if (url.scheme not in ("https", "http") or not url.netloc or not url.path.rstrip("/").endswith("/v1")
            or url.username or url.password or url.fragment or url.query):
        raise ValueError("Unsupported configured Messages endpoint")
    base = urlunsplit((url.scheme, url.netloc, url.path.rstrip("/")[:-3], "", ""))
    body = {"model": model, "max_tokens": 16, "messages": [{"role": "user", "content": "Reply only READY."}]}
    with httpx.Client(follow_redirects=False, timeout=20) as no_auth:
        status = no_auth.post(base + "/v1/messages", headers={"anthropic-version": "2023-06-01"}, json=body).status_code
    if status not in (401, 403):
        return {"result": "failed", "reason": "authentication_boundary_unproven", "unauthenticated_http_status": status}
    settings = root / "settings"
    settings.mkdir()
    env = {k: os.environ[k] for k in ("HOME", "PATH", "LANG", "LC_ALL", "SHELL", "TMPDIR") if k in os.environ}
    env.update(ANTHROPIC_BASE_URL=base, ANTHROPIC_AUTH_TOKEN=client.api_key, ANTHROPIC_MODEL=model,
               ANTHROPIC_DEFAULT_HAIKU_MODEL=model, CLAUDE_CONFIG_DIR=str(settings),
               CLAUDE_CODE_EFFORT_LEVEL="unset", CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
               DISABLE_AUTOUPDATER="1")
    client.close()
    proc = subprocess.run([sys.executable, str(Path(__file__).resolve()), "claude", "--model", model], cwd=root,
                          env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=215)
    result = json.loads(proc.stdout)
    result.update(route="configured_messages_backend", unauthenticated_http_status=status)
    return result


def check(provider, model, root):
    workspace = root / "workspace"
    workspace.mkdir()
    executable = shutil.which("agy" if provider == "antigravity" else "claude")
    if not executable:
        return {"provider": provider, "result": "unavailable", "reason": "missing_cli"}
    version = subprocess.run([executable, "--version"], capture_output=True, text=True, timeout=10)
    report = {"provider": provider, "cli_version": version.stdout.strip().splitlines()[0],
              "model_requested": model, "attempts": [], "result": "failed"}
    if provider == "claude":
        auth = subprocess.run([executable, "auth", "status", "--json"], capture_output=True, timeout=15)
        try:
            report["cli_logged_in"] = json.loads(auth.stdout).get("loggedIn") is True
        except (ValueError, AttributeError):
            report["cli_logged_in"] = None
    else:
        report["fresh_profile_control"] = agy_auth_control(executable, model, root)
    # The wrapper execs in place. The PID belongs to the actual native CLI.
    pid_path = root / "process"
    wrapper = root / "provider"
    wrapper.write_text("#!/bin/sh\nfor arg in \"$@\"; do\n"
                       "  if [ \"$arg\" = --output-format ]; then\n"
                       f"    echo $$ > {shlex.quote(str(pid_path))}\n    break\n  fi\ndone\n"
                       f"exec {shlex.quote(executable)} \"$@\"\n")
    wrapper.chmod(0o700)
    first, second = ("LIVE-" + secrets.token_hex(8) for _ in range(2))
    prompts = [(f"Memorize the first text label {first} for this conversation. Reply exactly READY.", "READY"),
               ("Return only the first label from the previous turn.", first)]
    if provider == "antigravity":
        prompts[1] = (f"Memorize a second text label {second}. Reply with only the FIRST label from the earlier turn.", first)
        prompts.append(("Return only the SECOND label from the previous turn.", second))
    session = ""
    prior = set()
    for index, (prompt, expected) in enumerate(prompts):
        began = time.monotonic()
        phase = {"phase": index + 1}
        report["attempts"].append(phase)
        announced_sessions = set()
        opts = {"workspace_path": str(workspace), "model": model, "timeout": 90, "idle_timeout": 60,
                "on_session_bound": lambda session_id, _: announced_sessions.add(session_id)}
        prompt = "This is a text-only test. Do not use any tools, files or external data. " + prompt
        adapter = (AgyAdapter(agy_bin=str(wrapper), brain_root=root / "isolated-brain-probe")
                   if provider == "antigravity" else ClaudeCodeAdapter(claude_bin=str(wrapper)))
        try:
            if provider == "claude":
                output = adapter.run_turn(prompt, access_mode="read-only", session_id=session or None,
                                          max_budget_usd=0.15, **opts)
            elif index == 0:
                output = adapter.run_turn(prompt, access_mode="full-access", effort="low", **opts)
            else:
                output = adapter.run_warm_turn(prompt, session_key="live-canary", conversation_id=session,
                                               access_mode="full-access", effort="low", **opts)
            actual = output.get("response") or ""
            phase["reply_matches"] = actual.strip().strip("`") == expected
            phase["transport"] = output.get("transport")
            phase["adapter_reported_model"] = output.get("model")
            observed = output.get("thread_id") or ""
            phase["session_matches"] = bool(observed and announced_sessions == {observed}
                                            and (index == 0 or observed == session))
            if index == 0:
                session = observed
            if not phase["reply_matches"] or not phase["session_matches"]:
                report["reason"] = "reply_or_session_mismatch"
                return report
        except Exception as exc:
            report["reason"] = failure_category(exc)
            return report
        finally:
            adapter.close()
            phase["seconds"] = round(time.monotonic() - began, 2)
            if pid_path.is_file():
                pid = int(pid_path.read_text().strip())
                pid_path.unlink()
                phase["fresh_process"] = pid not in prior
                prior.add(pid)
                deadline = time.monotonic() + 3
                while not process_ended(pid) and time.monotonic() < deadline:
                    time.sleep(0.03)
                phase["process_ended"] = process_ended(pid)
        if not phase.get("process_ended") or not phase.get("fresh_process"):
            report["reason"] = "process_boundary_unproven"
            return report
    authenticated = report["fresh_profile_control"]["login_prompt"] if provider == "antigravity" else report.get("cli_logged_in")
    if not authenticated:
        report["reason"] = "authentication_unproven"
        return report
    report["result"] = "passed"
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=["claude", "antigravity"])
    parser.add_argument("--model")
    parser.add_argument("--hermes-messages", action="store_true", help="use the configured Hermes backend for Claude")
    parser.add_argument("--hermes-runtime", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.hermes_messages and (args.provider != "claude" or args.model):
        parser.error("--hermes-messages requires claude and uses the backend's configured model")
    if args.hermes_messages and not args.hermes_runtime:
        command = subprocess.run(["hermes", "--print-runtime-command"], text=True, capture_output=True, timeout=15)
        runtime = json.loads(command.stdout)[0]
        sys.exit(subprocess.call([runtime, "-I", str(Path(__file__).resolve()), *sys.argv[1:], "--hermes-runtime"]))
    with tempfile.TemporaryDirectory(prefix="concile-live-native-") as directory:
        try:
            result = (configured_messages_check(Path(directory)) if args.hermes_messages else
                      check(args.provider, args.model or ("gemini-4-neon-low" if args.provider == "antigravity" else "haiku"),
                            Path(directory)))
        except Exception as exc:
            result = {"provider": args.provider, "result": "failed", "reason": failure_category(exc)}
    print(json.dumps(result, sort_keys=True))
    sys.exit(0 if result["result"] == "passed" else 1)
