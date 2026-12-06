"""Tests for Concile's local loopback HTTP bridge (used by Hermes Desktop & browser)."""

from __future__ import annotations

import json
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import concile_server
from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_http_bridge_serves_html_health_tools_and_blocks_cross_origin(tmp_path, monkeypatch):
    fake_html = tmp_path / "concile.html"
    fake_html.write_text("<!doctype html><html><body>Concile HTTP UI</body></html>", encoding="utf-8")
    monkeypatch.setenv("CONCILE_APP_HTML", str(fake_html))

    log = EventLog(db_path=tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log)
    srv = concile_server.ConcileServer(orch)
    port = _free_port()

    # Refuses non-loopback binds
    with pytest.raises(ValueError):
        concile_server.serve_http(srv, host="0.0.0.0", port=port)

    t = threading.Thread(
        target=concile_server.serve_http,
        args=(srv,),
        kwargs={"host": "127.0.0.1", "port": port},
        daemon=True,
    )
    t.start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(30):
        try:
            with urllib.request.urlopen(f"{base}/health", timeout=1) as r:
                health = json.loads(r.read().decode("utf-8"))
                assert health["ok"] is True
                break
        except Exception:  # noqa: BLE001 - readiness poll; retried until the deadline
            time.sleep(0.05)
    else:
        raise AssertionError("HTTP server did not start")

    with urllib.request.urlopen(f"{base}/", timeout=2) as r:
        html_body = r.read().decode("utf-8")
        assert "Concile HTTP UI" in html_body
        assert "concile_session" not in html_body

    # 1. Unauthenticated POST /api/tool MUST be rejected (401)
    unauth_req = urllib.request.Request(
        f"{base}/api/tool",
        data=json.dumps({"name": "concile_app_catalog", "arguments": {}}).encode("utf-8"),
        headers={"Content-Type": "application/json", "Origin": base},
        method="POST",
    )
    with pytest.raises(urllib.error.HTTPError) as unauth_exc:
        urllib.request.urlopen(unauth_req, timeout=2)
    assert unauth_exc.value.code == 401

    # 2. Mint single-use capability (normally via private UDS) and exchange via POST /api/session/exchange
    cap = srv.session_manager.mint_capability()["capability"]
    ex_req = urllib.request.Request(
        f"{base}/api/session/exchange",
        data=json.dumps({"capability": cap}).encode("utf-8"),
        headers={"Content-Type": "application/json", "Origin": base},
        method="POST",
    )
    with urllib.request.urlopen(ex_req, timeout=5) as r:
        cookie_hdr = (r.headers.get("Set-Cookie") or "").split(";", 1)[0]
        proof = json.loads(r.read())["session_proof"]
        assert cookie_hdr.startswith(f"concile_session_{port}=")

    # 3. Authenticated POST /api/tool succeeds (200)
    req = urllib.request.Request(
        f"{base}/api/tool",
        data=json.dumps({"name": "concile_app_catalog", "arguments": {}}).encode("utf-8"),
        headers={"Content-Type": "application/json", "Origin": base, "Cookie": cookie_hdr, "X-Concile-Proof": proof},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode("utf-8"))
        provs = data["structuredContent"]["providers"]
        assert set(provs.keys()) == {"antigravity", "codex", "claude", "hermes", "opencode", "pi", "acp", "hermes_acp"}

    bad_req = urllib.request.Request(
        f"{base}/api/tool",
        data=json.dumps({"name": "concile_app_catalog", "arguments": {}}).encode("utf-8"),
        headers={"Content-Type": "application/json", "Origin": "https://evil.example", "Cookie": cookie_hdr, "X-Concile-Proof": proof},
        method="POST",
    )
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        urllib.request.urlopen(bad_req, timeout=2)
    assert exc_info.value.code == 403
    orch.close()
