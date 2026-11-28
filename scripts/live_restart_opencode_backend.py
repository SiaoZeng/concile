"""Run with the Hermes SDK runtime to test OpenCode ACP on the already configured custom backend."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from live_restart_acp import run_probe


def resolve_route():
    from agent.auxiliary_client import resolve_provider_client
    from hermes_cli.config import load_config_readonly
    from hermes_cli.env_loader import load_hermes_dotenv

    before = dict(os.environ)
    try:
        load_hermes_dotenv()
        selection = load_config_readonly()["model"]
        name = selection["provider"].removeprefix("custom:")
        model = selection["default"]
        client, actual = resolve_provider_client("custom:" + name, model=model)
        if not client or actual != model:
            raise ValueError("Backend model mismatch")
        try:
            base = str(client.base_url).rstrip("/")
            origin = urlsplit(base)
            if origin.scheme not in {"https", "http"} or not origin.hostname or any((
                origin.username, origin.password, origin.query, origin.fragment,
            )):
                raise ValueError("Unexpected backend URL")
            authorization = client.auth_headers.get("Authorization", "")
            scheme, _, credential = authorization.partition(" ")
            if scheme.lower() != "bearer" or not credential:
                raise ValueError("Backend has no bearer authorization")
            return base, model, credential
        finally:
            client.close()
    finally:
        # The provider SDK can populate environment variables for multiple services.
        # Only the credential for the resolved endpoint belongs in the child.
        os.environ.clear()
        os.environ.update(before)


def run():
    import httpx

    base, model, credential = resolve_route()
    # Verify anonymous inference is actually rejected at the exact model endpoint.
    with httpx.Client(timeout=15, follow_redirects=False, trust_env=False) as http:
        response = http.post(base + "/chat/completions", json={
            "model": model, "messages": [{"role": "user", "content": "Reply READY."}], "max_tokens": 10,
        })
        denied = response.status_code
    if denied not in (401, 403):
        return {"authenticated_restart": False, "phase": "anonymous_control", "http_status": denied}

    alias = "livebench/selected"
    config = {
        "model": alias,
        "providers": {"livebench": {
            "name": "Live acceptance backend",
            "env": ["CONCILE_LIVE_BACKEND_BEARER"],
            "package": "@opencode/ai/providers/openai-compatible",
            "settings": {"baseURL": "${CONCILE_LIVE_BACKEND_URL}"},
            "models": {"selected": {"name": "Live acceptance model", "modelID": model}},
        }},
    }
    with tempfile.TemporaryDirectory(prefix="concile-private-opencode-") as home:
        config_dir = Path(home) / "config" / "opencode"
        config_dir.mkdir(parents=True)
        # Only variable references and the model mapping are stored in this test profile.
        (config_dir / "opencode.jsonc").write_text(json.dumps(config), encoding="utf-8")
        env = {
            "HOME": home, "XDG_CONFIG_HOME": str(config_dir.parent),
            "XDG_DATA_HOME": str(Path(home) / "data"), "XDG_CACHE_HOME": str(Path(home) / "cache"),
            "XDG_STATE_HOME": str(Path(home) / "state"), "CONCILE_LIVE_BACKEND_BEARER": credential,
            "CONCILE_LIVE_BACKEND_URL": base,
        }

        def check_route(_provider, _binary, turns):
            if all(turn["model"] == alias for turn in turns):
                return True, "matching_backend_and_anonymous_inference_denied"
            return False, "model_mismatch"

        result = run_probe("opencode", alias, client_env=env, route_check=check_route)
    result["backend"] = "configured_custom_openai_compatible"
    result["anonymous_inference_http_status"] = denied
    return result


if __name__ == "__main__":
    try:
        outcome = run()
    except Exception as exc:
        # Explicit allowlisting prevents SDK/HTTP exception text from revealing the endpoint or credentials.
        outcome = {"authenticated_restart": False, "error_type": type(exc).__name__}
    print(json.dumps(outcome, sort_keys=True))
    raise SystemExit(0 if outcome["authenticated_restart"] else 1)
