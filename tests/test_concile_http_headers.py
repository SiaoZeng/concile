"""Anti-framing headers of the loopback HTTP bridge (P0-6, clickjacking of Approve/Apply).

Every final response — app HTML, 304, JSON (incl. errors) and stdlib `send_error` pages — must carry
`X-Frame-Options: DENY` and a CSP with `frame-ancestors 'none'`; interim 1xx responses stay bare.
"""

from __future__ import annotations

import http.client
import socket
import threading
from typing import Iterator, Tuple

import pytest

from concile import http_transport

APP_CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src data: blob:; font-src data:; connect-src 'self'; base-uri 'none'; form-action 'none'; "
    "frame-ancestors 'none'"
)


class _FakeSessions:
    def validate_session(self, token: str, proof: str) -> bool:
        return False

    def exchange_capability(self, capability: str, existing_session: str = ""):
        return None


class _FakeServer:
    session_manager = _FakeSessions()

    def is_draining(self) -> bool:
        return False


@pytest.fixture()
def bridge(tmp_path, monkeypatch) -> Iterator[Tuple[str, int]]:
    html = tmp_path / "concile.html"
    html.write_text("<!doctype html><html><body>Concile header test</body></html>", encoding="utf-8")
    monkeypatch.setenv("CONCILE_APP_HTML", str(html))
    httpd = http_transport.make_http_server(_FakeServer(), host="127.0.0.1", port=0)
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield "127.0.0.1", int(httpd.server_address[1])
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _request(addr: Tuple[str, int], method: str, path: str, headers=None, body=None) -> http.client.HTTPResponse:
    conn = http.client.HTTPConnection(*addr, timeout=5)
    conn.request(method, path, body=body, headers=headers or {})
    resp = conn.getresponse()
    resp.read()
    conn.close()
    return resp


def _assert_frame_guard(resp: http.client.HTTPResponse) -> str:
    assert resp.headers.get_all("X-Frame-Options") == ["DENY"]
    csp = resp.headers.get_all("Content-Security-Policy") or []
    assert len(csp) == 1, csp
    assert "frame-ancestors 'none'" in csp[0]
    return csp[0]


def test_app_html_and_304_carry_full_csp_with_frame_ancestors(bridge):
    resp = _request(bridge, "GET", "/")
    assert resp.status == 200
    assert _assert_frame_guard(resp) == APP_CSP  # rest of the app CSP unchanged
    assert resp.headers["X-Content-Type-Options"] == "nosniff"

    not_modified = _request(bridge, "GET", "/index.html", headers={"If-None-Match": resp.headers["ETag"]})
    assert not_modified.status == 304
    assert _assert_frame_guard(not_modified) == APP_CSP

    head = _request(bridge, "HEAD", "/")
    assert head.status == 200
    assert _assert_frame_guard(head) == APP_CSP


@pytest.mark.parametrize(
    ("method", "path", "headers", "status"),
    [
        ("GET", "/health", {}, 200),
        ("GET", "/missing", {}, 404),
        ("GET", "/", {"Host": "evil.example"}, 403),
        ("POST", "/api/tool", {"Content-Type": "application/json"}, 403),  # no Origin
        ("PUT", "/", {}, 501),  # stdlib send_error HTML page
    ],
)
def test_every_other_response_is_unframeable(bridge, method, path, headers, status):
    all_headers = dict(headers)
    if method == "POST":
        all_headers.setdefault("Content-Length", "2")
    resp = _request(bridge, method, path, headers=all_headers, body=b"{}" if method == "POST" else None)
    assert resp.status == status
    csp = _assert_frame_guard(resp)
    assert csp == "default-src 'none'; frame-ancestors 'none'"


def test_authenticated_api_rejection_is_unframeable(bridge):
    host, port = bridge
    origin = f"http://{host}:{port}"
    resp = _request(
        bridge,
        "POST",
        "/api/tool",
        headers={"Content-Type": "application/json", "Origin": origin, "Content-Length": "2"},
        body=b"{}",
    )
    assert resp.status == 401
    _assert_frame_guard(resp)


def test_malformed_request_line_error_page_is_unframeable(bridge):
    with socket.create_connection(bridge, timeout=5) as sock:
        sock.sendall(b"GARBAGE\r\n\r\n")
        raw = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            raw += chunk
    head = raw.split(b"\r\n\r\n", 1)[0].decode("latin-1")
    assert head.startswith("HTTP/1.1 400") or head.startswith("HTTP/1.0 400"), head
    assert "X-Frame-Options: DENY" in head
    assert "Content-Security-Policy: default-src 'none'; frame-ancestors 'none'" in head


def test_interim_100_continue_stays_bare(bridge):
    host, port = bridge
    request = (
        f"POST /api/tool HTTP/1.1\r\nHost: {host}:{port}\r\nContent-Type: application/json\r\n"
        "Expect: 100-continue\r\nContent-Length: 2\r\n\r\n"
    ).encode("ascii")
    with socket.create_connection(bridge, timeout=5) as sock:
        sock.sendall(request)
        raw = b""
        while raw.count(b"\r\n\r\n") < 2:
            chunk = sock.recv(65536)
            if not chunk:
                break
            raw += chunk
    interim, final = raw.split(b"\r\n\r\n", 1)
    assert interim.decode("latin-1").strip() == "HTTP/1.1 100 Continue"
    final_head = final.split(b"\r\n\r\n", 1)[0].decode("latin-1")
    assert final_head.startswith("HTTP/1.1 403"), final_head
    assert "X-Frame-Options: DENY" in final_head
