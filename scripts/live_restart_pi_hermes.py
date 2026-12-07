"""Verify Pi or Hermes session continuity across two isolated native processes.

Only synthetic chat turns are sent. The JSON result excludes messages, session
identifiers, process identifiers and raw provider diagnostics. Operators choose
the model explicitly, with credentials resolved by the installed CLI.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from concile.event_log import EventLog
from concile.hermes_adapter import HermesAdapter
from concile.pi_adapter import PiAdapter
from concile.proc_utils import popen_group_kwargs, terminate_tree


def failure_category(message):
    value = message.lower()
    if "401" in value and "refresh" in value:
        return "oauth_refresh_http_401"
    if "401" in value or "unauthorized" in value or "authentication failed" in value:
        return "authentication_rejected"
    if "403" in value or "forbidden" in value:
        return "access_denied"
    if "429" in value or "rate limit" in value:
        return "rate_limited"
    if "refresh" in value and ("invalid" in value or "expired" in value):
        return "oauth_refresh_rejected"
    if "no credentials" in value or "no api key" in value:
        return "credentials_missing"
    if "timeout" in value or "time limit" in value:
        return "timeout"
    if "connection" in value or "network" in value:
        return "transport_failure"
    return "provider_or_protocol_error"


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@contextmanager
def hermes_owner(binary, profile, env):
    """Start only the new profile's standalone gateway. Never signal a discovered owner."""
    proc = subprocess.Popen([binary, "gateway", "run", "--no-supervise", "-q"], cwd=profile,
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            **popen_group_kwargs())
    try:
        deadline = time.monotonic() + 35
        record = Path(profile) / "gateway.pid"
        while time.monotonic() < deadline and proc.poll() is None:
            try:
                info = json.loads(record.read_text())
            except (OSError, ValueError):
                info = {}
            if info.get("pid") == proc.pid and Path(info.get("hermes_home", "")).resolve() == Path(profile).resolve():
                break
            time.sleep(0.1)
        else:
            raise RuntimeError("test gateway ownership not verified")
        yield proc.pid
        if proc.poll() is not None:
            raise RuntimeError("test gateway exited before verification")
    finally:
        if proc.poll() is None:
            terminate_tree(proc, grace=5)
        proc.wait(timeout=8)


def configured_pi_route(name, model, destination):
    """Bind Pi's temporary provider to the precise endpoint authorized by Hermes."""
    from agent.auxiliary_client import resolve_provider_client
    from hermes_cli.env_loader import load_hermes_dotenv

    # The native resolver may need the profile's dotenv settings. Only its
    # selected route may enter Pi's environment.
    with patch.dict(os.environ):
        load_hermes_dotenv()
        client, resolved_model = resolve_provider_client(name, model=model)
    if client is None:
        raise RuntimeError("configured provider unavailable")
    try:
        url = str(client.base_url)
        parsed = urlsplit(url)
        if resolved_model != model or parsed.scheme not in ("http", "https") or not parsed.hostname or (
            parsed.username or parsed.password or parsed.query or parsed.fragment
        ):
            raise ValueError("provider binding mismatch")
        http_type = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        anonymous = http_type(parsed.hostname, parsed.port, timeout=10)
        try:
            anonymous.request("GET", parsed.path.rstrip("/") + "/models")
            if anonymous.getresponse().status not in (401, 403):
                raise ValueError("private endpoint authentication requirement not verified")
        finally:
            anonymous.close()
        supported = {entry.id for entry in client.with_options(max_retries=0, timeout=15).models.list().data}
        if model not in supported or not isinstance(client.api_key, str) or not client.api_key:
            raise ValueError("model unavailable or authentication missing")
        # Only the reference is stored on disk. The credential goes directly
        # into the environment of the disposable Pi process for this endpoint.
        env_key = "CONCILE_LIVE_PI_ROUTE_KEY"
        cfg = {"providers": {"concile-private": {
            "baseUrl": url, "api": "openai-completions", "apiKey": "$" + env_key, "authHeader": True,
            "models": [{"id": model, "name": model, "maxTokens": 160}],
        }}}
        destination.mkdir(mode=0o700)
        (destination / "models.json").write_text(json.dumps(cfg), encoding="utf-8")
        return {env_key: client.api_key, "PI_CODING_AGENT_DIR": str(destination)}
    finally:
        client.close()


def hermes_sdk_runtime(script=None):
    """Run under the installed Hermes runtime with its SDK importable.

    Re-executes `script` (default: this file) with the interpreter `hermes --print-runtime-command` names
    unless it already runs on it, then puts the Hermes installation on `sys.path` and activates it.
    """
    binary = shutil.which("hermes")
    if not binary:
        raise RuntimeError("Hermes unavailable")
    info = subprocess.check_output([binary, "--version"], text=True, timeout=10)
    installation = next(line.split(": ", 1)[1] for line in info.splitlines() if line.startswith("Install directory: "))
    runtime = json.loads(subprocess.check_output([binary, "--print-runtime-command"], text=True, timeout=10))[0]
    if not Path(installation, "hermes_bootstrap.py").is_file():
        raise RuntimeError("Hermes SDK unavailable")
    if Path(sys.executable).resolve() != Path(runtime).resolve():
        os.execv(runtime, [runtime, str(Path(script or __file__).resolve()), *sys.argv[1:]])
    sys.path.insert(0, installation)
    import hermes_bootstrap  # noqa: F401


def probe(provider, model, hermes_provider, profiles_dir, pi_route=None):
    binary = shutil.which(provider)
    report = {"provider": provider, "requested_model": model, "status": "failed", "validated_turns": 0}
    if not binary:
        return dict(report, error="cli_unavailable")
    marker = "PINE-" + secrets.token_hex(8)
    prompts = [
        f"Remember this synthetic test marker for this conversation: {marker}. "
        "Use no tools. Reply with exactly ACK.",
        "What was the synthetic test marker in my previous message? Use no tools. "
        "Return only the marker, exactly as written.",
    ]
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="concile-live-restart-")))
        workspace = root / "workspace"
        workspace.mkdir()
        db = root / "concile.db"
        pid_file = root / "pid"
        launcher = root / "launch"
        owner_env = {}
        profile = ""
        pi_env = {}
        selected_model = model
        quote = shlex.quote
        # exec preserves the PID observed here. The next adapter can only pass
        # once this PID has exited and its own CLI reports the original session.
        lines = ["#!/bin/sh", f'echo "$$" > {quote(str(pid_file))}']
        if provider == "pi":
            cmd = [binary, "--no-context-files", "--no-skills", "--no-prompt-templates", '"$@"']
            if pi_route:
                try:
                    pi_env = configured_pi_route(pi_route, model, root / "pi-profile")
                except Exception as exc:
                    return dict(report, error=failure_category(str(exc)), stage="resolve_private_route")
                report["inference_provider"] = "configured-private"
                report["anonymous_catalog_rejected"] = True
                report["authenticated_catalog_confirmed"] = True
        else:
            if not profiles_dir.is_dir():
                return dict(report, error="hermes_native_profiles_directory_missing")
            # Native profile isolation keeps state.db in a new, private
            # directory. Hermes resolves the parent profile's login itself.
            profile = stack.enter_context(tempfile.TemporaryDirectory(dir=profiles_dir, prefix="concilelive-"))
            (Path(profile) / "config.yaml").write_text("gateway:\n  standalone: true\n", encoding="utf-8")
            owner_env = dict(os.environ, HERMES_HOME=profile)
            owner_env.pop("HERMES_TUI_GATEWAY_URL", None)
            lines.append("unset HERMES_TUI_GATEWAY_URL")
            lines.append(f"export HERMES_HOME={quote(profile)}")
            cmd = [binary, '"$@"', "--safe-mode", "--source", "tool", "--toolsets", "",
                   "--max-turns", "1", "--provider", hermes_provider]
            report["inference_provider"] = hermes_provider
        lines.append("exec " + " ".join(v if v == '"$@"' else quote(v) for v in cmd))
        launcher.write_text("\n".join(lines) + "\n", encoding="utf-8")
        launcher.chmod(0o700)
        pids = []
        owners = []
        rid = ""
        original = ""
        for index, prompt in enumerate(prompts):
            log = EventLog(db)
            adapter = (PiAdapter(pi_bin=str(launcher), session_dir=str(root / "pi_sessions"), env=pi_env)
                       if provider == "pi" else HermesAdapter(hermes_bin=str(launcher)))
            try:
                if pi_route:
                    matches = [entry for entry in adapter.list_models(force_refresh=True)
                               if entry["provider"] == "concile-private" and entry["modelId"] == model]
                    if len(matches) != 1:
                        return dict(report, error="private_model_missing_from_picker")
                    selected_model = matches[0]["id"]
                if not rid:
                    rid = log.create_room(title="Synthetic restart", workspace_path=str(workspace))["room_id"]
                    session_id = None
                else:
                    record = log.get_seat_session(rid, provider)
                    session_id = record and record.get("external_thread_id")
                    if not original or session_id != original or marker in prompt:
                        return dict(report, error="stored_binding_mismatch")
                def bind(sid, transport):
                    log.upsert_seat_session(rid, provider, external_thread_id=sid, transport=transport)
                with (hermes_owner(binary, profile, owner_env) if profile else nullcontext()) as owner:
                    result = adapter.run_turn(
                        prompt, run_key=f"synthetic-{index}", workspace_path=str(workspace),
                        model=selected_model, effort="low", session_id=session_id,
                        access_mode="read-only" if provider == "pi" else "full-access",
                        timeout=75, idle_timeout=60, on_session_bound=bind,
                    )
                if pi_route:
                    if result.get("model") != selected_model:
                        return dict(report, error="selected_model_mismatch")
                    report["picker_route_confirmed"] = True
                if owner:
                    if owner in owners or pid_alive(owner):
                        return dict(report, error="gateway_restart_not_observed")
                    owners.append(owner)
                response = (result.get("response") or "").strip()
                if response != ("ACK" if index == 0 else marker):
                    category = failure_category(response)
                    return dict(report, error="unexpected_model_response" if category == "provider_or_protocol_error" else category)
                if not result.get("thread_id"):
                    return dict(report, error="missing_session")
                if index == 0:
                    original = result["thread_id"]
                elif result["thread_id"] != original:
                    return dict(report, error="changed_session")
                report["validated_turns"] += 1
            except Exception as exc:
                return dict(report, error=failure_category(str(exc)), error_type=type(exc).__name__)
            finally:
                adapter.close()
                log.close()
            pid = int(pid_file.read_text().strip())
            if pid in pids or pid_alive(pid):
                return dict(report, error="restart_not_observed")
            pids.append(pid)
        report.update(status="passed", same_session=True, distinct_exited_processes=True,
                      marker_recalled_without_replay=True)
        if owners:
            report["distinct_exited_gateways"] = len(owners) == 2
        return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=["pi", "hermes"])
    parser.add_argument("--model", required=True)
    parser.add_argument("--hermes-provider", default="openai-codex")
    parser.add_argument("--pi-hermes-route", help="A named custom Hermes provider for Pi's isolated test profile")
    parser.add_argument("--hermes-profiles-dir", type=Path, default=Path.home() / ".hermes" / "profiles")
    args = parser.parse_args()
    if args.pi_hermes_route:
        if args.provider != "pi" or not args.pi_hermes_route.startswith("custom:"):
            parser.error("--pi-hermes-route requires pi and a named custom provider")
        hermes_sdk_runtime()
    result = probe(args.provider, args.model, args.hermes_provider, args.hermes_profiles_dir, args.pi_hermes_route)
    print(json.dumps(result, sort_keys=True))
    raise SystemExit(0 if result["status"] == "passed" else 1)
