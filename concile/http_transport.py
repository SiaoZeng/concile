"""Loopback HTTP/1.1 bridge and cached UI HTML loader for Concile."""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from concile import __version__
from concile.attachments import DEFAULT_MAX_FILE_BYTES
from concile.log import get_logger

logger = get_logger(__name__)

_REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_NAME = "concile"
SERVER_VERSION = __version__
_MAX_HTML_BYTES = 9_500_000


def _default_html_path() -> Path:
    override = (os.environ.get("CONCILE_APP_HTML") or "").strip()
    if override:
        return Path(override).expanduser()
    packaged = Path(__file__).with_name("concile.html")
    return packaged if packaged.is_file() else _REPO_ROOT / "ui" / "dist" / "concile.html"


def _missing_bundle_html() -> str:
    ui_dir = str(_REPO_ROOT / "ui").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return (
        "<!doctype html><html><head><meta charset='utf-8'><title>Concile</title></head>"
        "<body style='font-family:system-ui;padding:24px'><h3>Concile UI bundle missing</h3>"
        f"<p>Run <code>npm run build</code> in <code>{ui_dir}</code>.</p>"
        "</body></html>"
    )


# (path, mtime_ns, size) -> (text, utf-8 bytes, etag). The ~700 KB single-file bundle used to be
# re-read and re-encoded on every resources/read and every HTTP page load.
_HTML_CACHE_LOCK = threading.Lock()
_HTML_CACHE: Dict[str, Any] = {"key": None, "text": "", "raw": b"", "etag": ""}


def _load_app_html_cached() -> Dict[str, Any]:
    path = _default_html_path()
    try:
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    with _HTML_CACHE_LOCK:
        if key is not None and _HTML_CACHE["key"] == key:
            return dict(_HTML_CACHE)
    text = ""
    if key is not None and key[2] <= _MAX_HTML_BYTES:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
    raw = text.encode("utf-8") if text.strip() else b""
    if not raw or len(raw) > _MAX_HTML_BYTES:
        text = _missing_bundle_html()
        raw = text.encode("utf-8")
        key = None  # never cache the fallback page; pick up a fresh build immediately
    entry = {"key": key, "text": text, "raw": raw, "etag": '"' + hashlib.sha1(raw).hexdigest()[:20] + '"'}
    if key is not None:
        with _HTML_CACHE_LOCK:
            _HTML_CACHE.update(entry)
    return entry


def load_app_html() -> str:
    return str(_load_app_html_cached()["text"])



_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def _is_loopback_origin(origin: str, *, bound_port: Optional[int] = None) -> bool:
    if not origin:
        return False
    try:
        parsed = urlparse(origin.strip())
        if parsed.scheme != "http" or parsed.hostname not in _LOOPBACK_HOSTS:
            return False
        if parsed.username is not None or parsed.password is not None:
            return False
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            return False
        if bound_port is not None:
            eff_port = parsed.port if parsed.port is not None else 80
            if eff_port != int(bound_port):
                return False
        return True
    except Exception:
        logger.debug("malformed Origin header; rejecting it", exc_info=True)
        return False


def _is_loopback_host_header(host_header: str, *, bound_port: Optional[int] = None) -> bool:
    """DNS-rebinding & port-binding guard: Host must name the exact loopback endpoint."""
    if not host_header:
        return False
    try:
        parsed = urlparse(f"http://{host_header.strip()}")
        if parsed.hostname not in _LOOPBACK_HOSTS:
            return False
        if parsed.username is not None or parsed.password is not None:
            return False
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            return False
        if bound_port is not None:
            eff_port = parsed.port if parsed.port is not None else 80
            if eff_port != int(bound_port):
                return False
        return True
    except Exception:
        logger.debug("malformed Host header; rejecting it", exc_info=True)
        return False


_HTTP_CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src data: blob:; font-src data:; connect-src 'self'; base-uri 'none'; form-action 'none'; "
    "frame-ancestors 'none'"
)
# Minimal policy for every non-app response (JSON, 304 without a CSP, stdlib `send_error` pages).
_HTTP_FALLBACK_CSP = "default-src 'none'; frame-ancestors 'none'"


def _dumps_compact(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def make_http_server(srv: Any, *, host: str = "127.0.0.1", port: int = 8787) -> http.server.ThreadingHTTPServer:
    """Build (but do not start) the loopback HTTP bridge server with D6 auth guards."""
    if host not in _LOOPBACK_HOSTS:
        raise ValueError(f"Refusing non-loopback HTTP bind host: {host!r}")

    class _ConcileHTTPHandler(http.server.BaseHTTPRequestHandler):
        # HTTP/1.1 keep-alive: the UI polls several times per second; reusing the TCP connection
        # avoids a connect + new handler thread per request. Every response sets Content-Length.
        protocol_version = "HTTP/1.1"
        # Concile never speaks HTTP/0.9. With the stdlib default ("HTTP/0.9"), Python 3.9 answers a
        # malformed request line with a bare body (no status line, no headers), i.e. without the
        # frame-protection headers that end_headers() adds. HTTP/1.0 keeps them on every error page.
        default_request_version = "HTTP/1.0"
        timeout = 45  # idle keep-alive sockets release their thread (long-polls are <= 25 s)
        server_version = f"Concile/{SERVER_VERSION}"

        # Per-response bookkeeping for the anti-framing headers added in `end_headers`.
        _concile_status = 0
        _concile_csp_sent = False

        def log_message(self, format: str, *args: Any) -> None:
            return

        def send_response_only(self, code: int, message: Optional[str] = None) -> None:
            self._concile_status = int(code)
            self._concile_csp_sent = False
            super().send_response_only(code, message)

        def send_header(self, keyword: str, value: str) -> None:
            if keyword.lower() == "content-security-policy":
                self._concile_csp_sent = True
            super().send_header(keyword, value)

        def end_headers(self) -> None:
            # Single choke point for every final response (app HTML, 304, JSON, stdlib `send_error`):
            # the HTTP-mode UI is only ever opened top-level, so no origin may frame it — this blocks
            # clickjacking of Approve/Apply. MCP host mode delivers the HTML via `resources/read`
            # (no HTTP headers), so host-managed embedding is unaffected.
            if self._concile_status >= 200:
                super().send_header("X-Frame-Options", "DENY")
                if not self._concile_csp_sent:
                    super().send_header("Content-Security-Policy", _HTTP_FALLBACK_CSP)
            super().end_headers()

        def _bound_port(self) -> int:
            try:
                return int(self.server.server_address[1])
            except Exception:
                logger.debug("could not read the bound HTTP port; using the configured port", exc_info=True)
                return int(port)

        def _send_bytes(self, code: int, raw: bytes, content_type: str, extra: Optional[Dict[str, str]] = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            if raw and self.command != "HEAD":
                self.wfile.write(raw)

        def _send_json(
            self,
            code: int,
            payload: Dict[str, Any],
            *,
            close: bool = False,
            extra: Optional[Dict[str, str]] = None,
        ) -> None:
            if close:
                self.close_connection = True
            headers = {"Cache-Control": "no-store"}
            if extra:
                headers.update(extra)
            self._send_bytes(code, _dumps_compact(payload), "application/json; charset=utf-8", headers)

        def _host_ok(self) -> bool:
            if _is_loopback_host_header(self.headers.get("Host", ""), bound_port=self._bound_port()):
                return True
            self._send_json(403, {"error": "Forbidden host."}, close=True)
            return False

        def _extract_session_token(self) -> str:
            raw_cookie = self.headers.get("Cookie", "")
            if raw_cookie:
                target_name = f"concile_session_{self._bound_port()}"
                for pair in raw_cookie.split(";"):
                    if "=" not in pair:
                        continue
                    cname, cval = pair.split("=", 1)
                    if cname.strip() == target_name:
                        cleaned = cval.strip().strip('"')
                        if cleaned:
                            return cleaned
            hdr_tok = (self.headers.get("X-Concile-Session") or "").strip()
            return hdr_tok

        def _drain_small_body(self) -> bool:
            """Consume small unread POST bodies so HTTP/1.1 keep-alive connections stay aligned."""
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                logger.debug("invalid Content-Length header", exc_info=True)
                return False
            if length <= 0:
                return True
            if length > 2_000_000:
                return False
            try:
                self.rfile.read(length)
                return True
            except Exception:
                logger.debug("could not drain a small request body", exc_info=True)
                return False

        def _read_json_body(self, max_bytes: int = 2_000_000) -> Optional[Dict[str, Any]]:
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = -1
            if length <= 0 or length > max_bytes:
                self._send_json(400, {"error": "Invalid request body size."}, close=True)
                return None
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8", errors="replace"))
            except Exception as exc:
                logger.debug("invalid JSON request body", exc_info=True)
                self._send_json(400, {"error": f"Invalid JSON: {exc}"})
                return None
            if not isinstance(body, dict):
                self._send_json(400, {"error": "Request body must be a JSON object."})
                return None
            return body

        def do_HEAD(self) -> None:
            self.do_GET()

        def do_GET(self) -> None:
            if not self._host_ok():
                return
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                entry = _load_app_html_cached()
                etag = str(entry["etag"])
                headers = {
                    "Cache-Control": "no-cache",
                    "ETag": etag,
                    "Referrer-Policy": "no-referrer",
                    # Defense in depth for the browser/Hermes webview: the single-file bundle needs
                    # only inline script/style and same-origin fetch; nothing may load or beacon out.
                    "Content-Security-Policy": _HTTP_CSP,
                }
                inm = self.headers.get("If-None-Match", "")
                if inm and etag in [t.strip() for t in inm.split(",")]:
                    self.send_response(304)
                    for k, v in headers.items():
                        self.send_header(k, v)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self._send_bytes(200, entry["raw"], "text/html; charset=utf-8", headers)
                return
            if path == "/health":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "server": SERVER_NAME,
                        "version": SERVER_VERSION,
                        "draining": srv.is_draining(),
                    },
                )
                return
            self._send_json(404, {"error": "Not found"})

        def do_POST(self) -> None:
            if not self._host_ok():
                return
            origin = self.headers.get("Origin", "")
            if (not _is_loopback_origin(origin, bound_port=self._bound_port())
                    or origin.lower() != "http://" + self.headers.get("Host", "").lower()):
                self._send_json(403, {"error": "Cross-origin requests are forbidden."}, close=True)
                return
            path = urlparse(self.path).path
            if path not in ("/api/tool", "/api/session/exchange"):
                self._send_json(404, {"error": "Not found"}, close=True)
                return
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                # HTML forms cannot send application/json -> blocks CSRF-style simple requests.
                self._send_json(415, {"error": "Content-Type must be application/json."}, close=True)
                return

            if path == "/api/session/exchange":
                body = self._read_json_body()
                if body is None:
                    return
                cap = body.get("capability")
                exchanged = srv.session_manager.exchange_capability(str(cap or ""), existing_session=self._extract_session_token())
                if exchanged is None:
                    self._send_json(401, {"error": "Invalid, expired, or already used capability."})
                    return
                cookie_val = f"concile_session_{self._bound_port()}={exchanged['session_token']}; HttpOnly; SameSite=Strict; Path=/api/"
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "boot_id": exchanged["boot_id"],
                        "expires_at": exchanged["expires_at"],
                        "session_proof": exchanged["session_proof"],
                    },
                    extra={"Set-Cookie": cookie_val},
                )
                return

            # `/api/tool` requires a valid worker-boot-bound web session (Spec v2 D6).
            token = self._extract_session_token()
            if not srv.session_manager.validate_session(token, self.headers.get("X-Concile-Proof", "")):
                keep_ok = self._drain_small_body()
                self._send_json(
                    401,
                    {
                        "error": "Authentication required. Open Concile via a local host capability link.",
                        "auth_required": True,
                    },
                    close=not keep_ok,
                )
                return

            upload_limit = 4 * ((DEFAULT_MAX_FILE_BYTES + 2) // 3) + 65_536
            body = self._read_json_body(max_bytes=upload_limit)
            if body is None:
                return
            name = str(body.get("name") or "")
            arguments = body.get("arguments") if isinstance(body.get("arguments"), dict) else {}
            rpc_reply = srv.handle_rpc(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
            ) or {}
            if "error" in rpc_reply:
                self._send_json(400, {"isError": True, "error": rpc_reply["error"].get("message", "RPC error")})
                return
            self._send_json(200, rpc_reply.get("result") or {})

    class _Server(http.server.ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True
        request_queue_size = 64
        _conn_sem = threading.BoundedSemaphore(64)

        def process_request_thread(self, request, client_address):
            try:
                super().process_request_thread(request, client_address)
            finally:
                self._conn_sem.release()

        def process_request(self, request, client_address):
            if not self._conn_sem.acquire(timeout=5.0):
                self.shutdown_request(request)
                return
            try:
                super().process_request(request, client_address)
            except BaseException:
                self._conn_sem.release()
                raise

    if host == "::1":
        _Server.address_family = __import__("socket").AF_INET6
    return _Server((host, int(port)), _ConcileHTTPHandler)


def serve_http(srv: Any, *, host: str = "127.0.0.1", port: int = 8787) -> int:
    """Serve the exact same Concile UI & tool API over local loopback HTTP (for Hermes Desktop / browser)."""
    httpd = make_http_server(srv, host=host, port=port)
    srv.warm_catalog()
    bound_port = int(httpd.server_address[1])
    url_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    sys.stderr.write(f"Concile HTTP server listening on http://{url_host}:{bound_port}/\n")
    sys.stderr.flush()
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0

