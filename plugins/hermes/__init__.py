"""Hermes Desktop & CLI plugin for the Concile Multi-Provider Chat.

Registers `/concile` (and the `concile_open` tool) to auto-start Concile's local
loopback HTTP server (`http://127.0.0.1:8787/`) against the shared `~/.concile/concile.db`
and open an authenticated session in the default macOS browser.

Supports multilingual responses (`en`, `zh-TW`, `de`) synchronized via `concile.db` or `CONCILE_LANG`.
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Optional, Tuple

# Runs inside the Hermes host process: log through the host's standard logging configuration.
logger = logging.getLogger("concile.hermes_plugin")

_DEFAULT_REPO_HINT = "__CONCILE_REPO_DIR__"
CONCILE_REPO = Path(
    os.environ.get("CONCILE_REPO_DIR")
    or (_DEFAULT_REPO_HINT if _DEFAULT_REPO_HINT != "__CONCILE_REPO_DIR__" else str(Path(__file__).resolve().parents[2]))
).expanduser()
CONCILE_DATA_DIR = Path(os.environ.get("CONCILE_DATA_DIR") or (Path.home() / ".concile")).expanduser()
CONCILE_HOST = "127.0.0.1"


def _load_i18n():
    if str(CONCILE_REPO) not in sys.path and CONCILE_REPO.is_dir():
        sys.path.insert(0, str(CONCILE_REPO))
    from concile import i18n as _i18n  # type: ignore

    return _i18n


def _parse_port(raw: Optional[str]) -> int:
    try:
        port = int(str(raw or "").strip() or "8787")
    except ValueError:
        return 8787
    return port if 1 <= port <= 65535 else 8787


CONCILE_PORT = _parse_port(os.environ.get("CONCILE_HTTP_PORT"))
CONCILE_URL = f"http://{CONCILE_HOST}:{CONCILE_PORT}/"
_START_TIMEOUT_S = 12.0

# Loopback health checks must never be routed through HTTP(S)_PROXY environment settings.
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_START_LOCK = threading.Lock()


def _db_path() -> Path:
    return CONCILE_DATA_DIR / "concile.db"


def _read_db_locale() -> str:
    path = _db_path()
    if not path.is_file():
        return ""
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
        row = conn.execute("SELECT value FROM meta WHERE key = 'ui_locale'").fetchone()
        return str(row[0]) if row and row[0] else ""
    except Exception:
        logger.debug("Concile UI locale could not be read from the database", exc_info=True)
        return ""
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                logger.debug("closing the read-only Concile database failed", exc_info=True)


def _set_worker_locale(locale: str) -> str:
    norm = _load_i18n().normalize_locale(locale)
    if not norm:
        raise ValueError(f"Unsupported locale: {locale!r}")
    worker = _load_worker_mod()
    worker.ensure_worker_running(CONCILE_DATA_DIR, python_bin=_python_bin())
    client = worker.WorkerClient(CONCILE_DATA_DIR)
    request_id = uuid.uuid4().hex
    def dispatch(action: str):
        args = {"action": action, "client_request_id": request_id}
        if action == "set_locale":
            args["locale"] = norm
        return client.call("tools/call", {"name": "concile_app_dispatch", "arguments": args}, timeout=10)
    try:
        result = dispatch("set_locale")
    except worker.WorkerIncompatibleError:
        raise
    except worker.WorkerError:
        # The setting may already have been committed. Ensure the worker is reachable and read its receipt.
        worker.ensure_worker_running(CONCILE_DATA_DIR, python_bin=_python_bin())
        result = dispatch("request_status")
    if not isinstance(result, dict) or result.get("isError"):
        raise RuntimeError("Locale update was not acknowledged.")
    receipt = result.get("structuredContent") or {}
    if receipt.get("action") != "set_locale" or receipt.get("client_request_id") != request_id:
        raise RuntimeError("Locale update returned an unrelated receipt.")
    return norm


def _active_locale(explicit: Optional[str] = None) -> str:
    try:
        i18n = _load_i18n()
        return i18n.resolve_locale(explicit=explicit, stored=_read_db_locale())
    except Exception:
        logger.debug("Concile locale resolution failed; using en", exc_info=True)
        return "en"


def _t(key: str, locale: Optional[str] = None, **kwargs: Any) -> str:
    try:
        i18n = _load_i18n()
        return i18n.t(key, locale or _active_locale(), **kwargs)
    except Exception:
        logger.debug("Concile i18n lookup failed for %s; using the key", key, exc_info=True)
        return key


def _health() -> Optional[dict]:
    try:
        with _NO_PROXY_OPENER.open(f"{CONCILE_URL}health", timeout=1.2) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return data if isinstance(data, dict) else None
    except Exception:
        logger.debug("Concile HTTP health check failed", exc_info=True)
        return None


def _is_running() -> bool:
    data = _health()
    return bool(data and data.get("ok") and data.get("server", "concile") == "concile")


def _port_in_use() -> bool:
    try:
        with socket.create_connection((CONCILE_HOST, CONCILE_PORT), timeout=0.4):
            return True
    except OSError:
        return False


def _python_bin() -> str:
    override = (os.environ.get("CONCILE_PYTHON") or "").strip()
    if override and Path(override).is_file():
        return override
    return "/usr/bin/python3" if Path("/usr/bin/python3").is_file() else sys.executable


def _load_worker_mod():
    if str(CONCILE_REPO) not in sys.path and CONCILE_REPO.is_dir():
        sys.path.insert(0, str(CONCILE_REPO))
    from concile import worker as _worker  # type: ignore

    return _worker


def _open_authenticated_browser(target_url: Optional[str] = None) -> bool:
    """Hand the private URL directly to Launch Services over stdin."""
    if sys.platform != "darwin":
        return False
    try:
        client = _load_worker_mod().WorkerClient(CONCILE_DATA_DIR)
        status = client.handshake(expected_data_dir=CONCILE_DATA_DIR, timeout=3.0)
        expected_url = target_url or CONCILE_URL
        if status.get("http_url") != expected_url:
            return False
        minted = client.call("auth/mint_capability", {"ttl_seconds": 90.0}, timeout=3.0)
        cap = minted.get("capability")
        if (not isinstance(cap, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", cap)
                or minted.get("boot_id") != status.get("boot_id")):
            return False
        script = (
            "ObjC.import('AppKit');"
            "const data = $.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile;"
            "const url = $.NSString.alloc.initWithDataEncoding(data, $.NSUTF8StringEncoding);"
            "if (!$.NSWorkspace.sharedWorkspace.openURL($.NSURL.URLWithString(url))) "
            "throw Error('browser unavailable');"
        )
        launched = subprocess.run(
            ["/usr/bin/osascript", "-l", "JavaScript", "-e", script],
            input=f"{expected_url}#cap={cap}".encode(),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
        )
        return launched.returncode == 0
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return False


def _open_reported_url(info: Optional[str]) -> bool:
    """Open the URL reported by `_ensure_http_server` (the worker may serve a non-default port)."""
    if info and info != CONCILE_URL:
        return _open_authenticated_browser(info)
    return _open_authenticated_browser()


def _ensure_http_server(locale: Optional[str] = None) -> Tuple[bool, str]:
    loc = locale or _active_locale()
    with _START_LOCK:  # concurrent /concile invocations must not race two servers onto one port
        # Prefer the canonical UDS worker for CONCILE_DATA_DIR so we never confuse a foreign data_dir on the same port.
        try:
            worker_mod = _load_worker_mod()
            client = worker_mod.WorkerClient(CONCILE_DATA_DIR)
            client.handshake(expected_data_dir=CONCILE_DATA_DIR, timeout=1.5)
            ensured = client.call("worker/ensure_http", {"host": CONCILE_HOST, "port": CONCILE_PORT}, timeout=5.0)
            active_url = str((ensured or {}).get("http_url") or CONCILE_URL)
            if active_url:
                return True, active_url
        except Exception:
            logger.debug("Concile worker could not ensure the HTTP bridge; probing the port instead", exc_info=True)
        if _is_running():
            return True, CONCILE_URL
        if _port_in_use():
            return False, _t("hermes_plugin.port_busy", loc, port=CONCILE_PORT)
        server_script = CONCILE_REPO / "concile_server.py"
        if not server_script.is_file():
            return False, _t("hermes_plugin.server_missing", loc, path=server_script)
        log_dir = CONCILE_DATA_DIR
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "concile-http.log"
        env = dict(os.environ)
        env.setdefault("PYTHONUNBUFFERED", "1")
        with os.fdopen(os.open(log_path, os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "ab") as log_fh:
            proc = subprocess.Popen(
                [
                    _python_bin(),
                    str(server_script),
                    "--worker",
                    "--http",
                    "--host",
                    CONCILE_HOST,
                    "--port",
                    str(CONCILE_PORT),
                    "--data-dir",
                    str(CONCILE_DATA_DIR),
                ],
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=log_fh,
                cwd=str(CONCILE_REPO),
                env=env,
                start_new_session=True,
            )
        deadline = time.monotonic() + _START_TIMEOUT_S
        delay = 0.05
        while time.monotonic() < deadline:
            if _is_running():
                return True, CONCILE_URL
            code = proc.poll()
            if code is not None:
                # Fail fast with the real reason instead of waiting for the full timeout.
                if _is_running():  # another instance won the race for the port
                    return True, CONCILE_URL
                return False, _t("hermes_plugin.exited", loc, code=code, log=log_path)
            time.sleep(delay)
            delay = min(0.3, delay * 1.5)
        return False, _t("hermes_plugin.start_timeout", loc, log=log_path)


def _handle_concile_command(raw_args: str) -> str:
    raw = (raw_args or "").strip()
    parts = raw.split(None, 1)
    cmd = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""
    loc = _active_locale()

    if cmd in ("lang", "locale", "language"):
        if not rest:
            return _t("hermes_plugin.lang_set", loc, lang=loc, db=_db_path())
        try:
            saved = _set_worker_locale(rest)
            return _t("hermes_plugin.lang_set", saved, lang=saved, db=_db_path())
        except ValueError:
            return _t("hermes_plugin.lang_invalid", loc, raw=rest)
        except (OSError, RuntimeError):
            return _t("hermes_plugin.lang_failed", loc)

    if cmd == "status":
        data = _health()
        running = bool(data and data.get("ok"))
        version = f" v{data.get('version')}" if running and data and data.get("version") else ""
        state = _t("hermes_plugin.status_active" if running else "hermes_plugin.status_stopped", loc)
        return _t(
            "hermes_plugin.status_line",
            loc,
            state=state,
            version=version,
            url=CONCILE_URL,
            db=_db_path(),
            lang=loc,
        )

    if cmd and cmd != "open":
        return "Usage: /concile [open|status|lang <en|zh-TW|de>]"

    ok, info = _ensure_http_server(loc)
    if not ok:
        return _t("hermes_plugin.start_failed", loc, info=info)
    if not _open_reported_url(info):
        return _t("hermes_plugin.open_failed", loc)
    return _t("hermes_plugin.running_msg", loc, url=info or CONCILE_URL, db=_db_path())


def register(ctx):
    ctx.register_command(
        "concile",
        handler=_handle_concile_command,
        description="Start and open Concile Multi-Provider Chat (Antigravity, Codex, Claude, Hermes · EN / 繁體中文 / DE)",
        args_hint="[open|status|lang <en|zh-TW|de>]",
    )
    if hasattr(ctx, "register_tool"):
        def _tool_open(args: dict, **_kw) -> str:
            loc_arg = args.get("locale") if isinstance(args, dict) else None
            loc = _active_locale(loc_arg if isinstance(loc_arg, str) else None)
            if isinstance(loc_arg, str) and loc_arg.strip():
                try:
                    loc = _set_worker_locale(loc_arg)
                except ValueError:
                    return json.dumps({"ok": False, "message": _t("hermes_plugin.lang_invalid", loc, raw=loc_arg)}, ensure_ascii=False)
                except (OSError, RuntimeError):
                    return json.dumps({"ok": False, "message": _t("hermes_plugin.lang_failed", loc)}, ensure_ascii=False)
            ok, info = _ensure_http_server(loc)
            # F29: open (and report) the URL the worker actually serves, exactly like `/concile`.
            url = (info or CONCILE_URL) if ok else ""
            if ok and not _open_reported_url(info):
                ok, info, url = False, _t("hermes_plugin.open_failed", loc), ""
            return json.dumps({"ok": ok, "url": url, "locale": loc, "message": info}, ensure_ascii=False)

        try:
            ctx.register_tool(
                name="concile_open",
                toolset="concile",
                schema={
                    "name": "concile_open",
                    "description": "Start Concile Multi-Provider Chat local web UI (shared with Antigravity, ChatGPT Desktop & Claude Desktop) and open its authenticated session in the default macOS browser.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "locale": {
                                "type": "string",
                                "description": "Optional UI language (`en`, `zh-TW`, `de`).",
                            }
                        },
                        "additionalProperties": False,
                    },
                },
                handler=_tool_open,
            )
        except Exception:
            logger.warning("registering the concile_open tool with Hermes failed", exc_info=True)
