"""Tests for Concile secure room-scoped attachment store (Slice C.5: Spec v2 P1-C1)."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from concile.attachments import (  # noqa: E402
    AttachmentDisabledError,
    AttachmentNotFoundError,
    AttachmentQuotaError,
    AttachmentSecurityError,
    AttachmentStore,
    AttachmentValidationError,
    sanitize_filename,
    sanitize_preview_text,
)

# Minimal valid binary headers for allowed image & PDF formats
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 16
JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
WEBP_BYTES = b"RIFF\x10\x00\x00\x00WEBPVP8 \x04\x00\x00\x00\x00\x00\x00\x00"
GIF_BYTES = b"GIF89a\x01\x00\x01\x00\x00\x00\x00;"
PDF_BYTES = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n"


def test_allowed_uploads_and_sha256_deduplication(tmp_path):
    store = AttachmentStore(tmp_path / "data")
    rid = "room_alpha"

    txt = store.add_bytes(rid, b"Hello Concile\nLine 2", filename="notes.txt", mime_type="text/plain")
    md = store.add_bytes(rid, b"# Heading\n- item", filename="plan.md")
    csv_att = store.add_bytes(rid, b"a,b\n1,2\n", filename="data.csv")
    jsn = store.add_bytes(rid, b'{"ok": true}', filename="cfg.json")
    pdf = store.add_bytes(rid, PDF_BYTES, filename="spec.pdf")
    png = store.add_bytes(rid, PNG_BYTES, filename="shot.png")
    jpg = store.add_bytes(rid, JPEG_BYTES, filename="photo.jpg")
    webp = store.add_bytes(rid, WEBP_BYTES, filename="img.webp")
    gif = store.add_bytes(rid, GIF_BYTES, filename="anim.gif")

    assert txt["mime_type"] == "text/plain"
    assert txt["deduplicated"] is False
    assert "Hello Concile" in txt["preview"]
    assert md["mime_type"] == "text/markdown"
    assert csv_att["mime_type"] == "text/csv"
    assert jsn["mime_type"] == "application/json"
    assert pdf["mime_type"] == "application/pdf" and pdf["preview"] == ""
    assert png["mime_type"] == "image/png" and png["preview"] == ""
    assert jpg["mime_type"] == "image/jpeg"
    assert webp["mime_type"] == "image/webp"
    assert gif["mime_type"] == "image/gif"

    assert store.read_attachment_bytes(rid, txt["attachment_id"]) == b"Hello Concile\nLine 2"
    assert store.read_attachment_bytes(rid, png["attachment_id"]) == PNG_BYTES

    usage_before_dedup = store.room_usage_bytes(rid)

    # Identical bytes in same room & same scope -> deduplicated=True, reuses blob & attachment_id
    dup = store.add_bytes(rid, b"Hello Concile\nLine 2", filename="copy.txt", mime_type="text/plain")
    assert dup["deduplicated"] is True
    assert dup["attachment_id"] == txt["attachment_id"]
    assert dup["storage_path"] == txt["storage_path"]
    assert store.room_usage_bytes(rid) == usage_before_dedup

    # Identical bytes scoped to two different seats -> reuses physical blob, keeps independent records
    s_a = store.add_bytes(rid, b"shared payload", filename="a.txt", seat_handle="codex")
    s_b = store.add_bytes(rid, b"shared payload", filename="b.txt", seat_handle="hermes")
    assert s_a["deduplicated"] is False
    assert s_b["deduplicated"] is True
    assert s_a["attachment_id"] != s_b["attachment_id"]
    assert s_a["storage_path"] == s_b["storage_path"]
    # Deleting s_a must NOT delete the shared blob while s_b still references it
    assert store.delete_attachment(rid, s_a["attachment_id"], seat_handle="codex") is True
    assert store.read_attachment_bytes(rid, s_b["attachment_id"], seat_handle="hermes") == b"shared payload"
    # Deleting s_b now removes the underlying blob
    blob_path = Path(s_b["storage_path"])
    assert store.delete_attachment(rid, s_b["attachment_id"], seat_handle="hermes") is True
    assert not blob_path.exists()


def test_file_and_room_quota_rejection(tmp_path):
    store = AttachmentStore(tmp_path / "data", max_file_bytes=100, max_room_bytes=150)
    rid = "room_quota"

    # Single oversized file rejected
    with pytest.raises(AttachmentQuotaError):
        store.add_bytes(rid, b"x" * 101, filename="big.txt", mime_type="text/plain")

    # Also rejected via add_from_path
    ws = tmp_path / "ws"
    ws.mkdir()
    big_file = ws / "big.txt"
    big_file.write_bytes(b"y" * 101)
    with pytest.raises(AttachmentQuotaError):
        store.add_from_path(rid, big_file, workspace_path=ws)

    # First 90 bytes fits
    a1 = store.add_bytes(rid, b"a" * 90, filename="a1.txt", mime_type="text/plain")
    assert store.room_usage_bytes(rid) == 90

    # Deduplicated re-upload of same 90 bytes does NOT trigger room quota overflow
    a1_dup = store.add_bytes(rid, b"a" * 90, filename="a1_dup.txt", mime_type="text/plain")
    assert a1_dup["deduplicated"] is True
    assert store.room_usage_bytes(rid) == 90

    # Second distinct 70-byte file overflows 150-byte room quota (90 + 70 > 150)
    with pytest.raises(AttachmentQuotaError):
        store.add_bytes(rid, b"b" * 70, filename="b2.txt", mime_type="text/plain")

    # 60-byte file fits exactly (90 + 60 == 150)
    a2 = store.add_bytes(rid, b"b" * 60, filename="b2_ok.txt", mime_type="text/plain")
    assert a2["size_bytes"] == 60
    assert store.room_usage_bytes(rid) == 150


def test_disallowed_mime_extensions_and_magic_spoofing_rejected(tmp_path):
    store = AttachmentStore(tmp_path / "data")
    rid = "room_mime"

    for fname, mime, payload in (
        ("page.html", "text/html", b"<html><body>hi</body></html>"),
        ("vector.svg", "image/svg+xml", b"<svg onload=alert(1)></svg>"),
        ("script.js", "application/javascript", b"alert(1);"),
        ("style.css", "text/css", b"body{background:red}"),
        ("evil.html", "text/plain", b"plain text disguised with html extension"),
        ("evil.svg", "text/plain", b"plain text disguised with svg extension"),
        ("run.exe", "text/plain", b"plain text with exe extension"),
        ("run.sh", "text/plain", b"#!/bin/sh\nrm -rf /"),
        ("elf.txt", "text/plain", b"\x7fELF\x02\x01\x01\x00"),
        ("macho.txt", "text/plain", b"\xcf\xfa\xed\xfe\x07\x00\x00\x01"),
        ("pe.txt", "text/plain", b"MZ\x90\x00\x03\x00\x00\x00"),
        ("nul.txt", "text/plain", b"hello\x00world"),
        ("fake.png", "image/png", b"<html>not a png</html>"),
        ("fake.jpg", "image/jpeg", b"not a jpeg"),
        ("fake.gif", "image/gif", b"not a gif"),
        ("fake.webp", "image/webp", b"RIFF\x00\x00\x00\x00AVI "),
        ("fake.pdf", "application/pdf", b"not a pdf"),
    ):
        with pytest.raises(AttachmentValidationError):
            store.add_bytes(rid, payload, filename=fname, mime_type=mime)

    # Filename traversal sanitization
    assert sanitize_filename("../../etc/notes.txt") == "notes.txt"
    assert sanitize_filename("foo\\bar\\..\\baz..txt") == "baz_txt"
    for bad_name in ("", "..", "../..", "/", "\\"):
        with pytest.raises(AttachmentValidationError):
            sanitize_filename(bad_name)


def test_symlink_and_workspace_escape_rejected(tmp_path):
    data_dir = tmp_path / "data"
    store = AttachmentStore(data_dir)
    rid = "room_sec"

    ws = tmp_path / "workspace"
    ws.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    inside_file = ws / "ok.txt"
    inside_file.write_text("safe workspace content", encoding="utf-8")
    outside_file = outside / "secret.txt"
    outside_file.write_text("outside secret", encoding="utf-8")

    # Valid file inside workspace succeeds
    att = store.add_from_path(rid, inside_file, workspace_path=ws)
    assert store.read_attachment_bytes(rid, att["attachment_id"]) == b"safe workspace content"

    # Valid file in extra allowed_dirs succeeds
    extra = tmp_path / "extra_dir"
    extra.mkdir()
    extra_file = extra / "doc.md"
    extra_file.write_text("# Allowed extra", encoding="utf-8")
    att_extra = store.add_from_path(rid, extra_file, workspace_path=ws, allowed_dirs=[extra])
    assert att_extra["filename"] == "doc.md"

    # Missing workspace_path and allowed_dirs -> fail-closed
    with pytest.raises(AttachmentSecurityError):
        store.add_from_path(rid, inside_file)

    # Direct outside path & relative ../ escape rejected
    with pytest.raises(AttachmentSecurityError):
        store.add_from_path(rid, outside_file, workspace_path=ws)
    with pytest.raises(AttachmentSecurityError):
        store.add_from_path(rid, ws / ".." / "outside" / "secret.txt", workspace_path=ws)

    # Symlink source file pointing outside workspace rejected
    sym_escape = ws / "escape_link.txt"
    os.symlink(outside_file, sym_escape)
    with pytest.raises(AttachmentSecurityError):
        store.add_from_path(rid, sym_escape, workspace_path=ws)

    # Symlink source file pointing INSIDE workspace is ALSO rejected (zero symlinks)
    sym_inside = ws / "inside_link.txt"
    os.symlink(inside_file, sym_inside)
    with pytest.raises(AttachmentSecurityError):
        store.add_from_path(rid, sym_inside, workspace_path=ws)

    # Intermediate symlink directory escaping workspace rejected
    sym_dir = ws / "linked_dir"
    os.symlink(outside, sym_dir)
    with pytest.raises(AttachmentSecurityError):
        store.add_from_path(rid, sym_dir / "secret.txt", workspace_path=ws)

    # Symlinked room_dir rejected
    sym_room_target = tmp_path / "hijack_room"
    sym_room_target.mkdir()
    os.symlink(sym_room_target, data_dir / "attachments" / "room_symlinked")
    with pytest.raises(AttachmentSecurityError):
        store.add_bytes("room_symlinked", b"hello", filename="a.txt")
    with pytest.raises(AttachmentSecurityError):
        store.list_attachments("room_symlinked")

    # Symlinked attachments root_dir rejected
    bad_data = tmp_path / "bad_data"
    bad_data.mkdir()
    os.symlink(sym_room_target, bad_data / "attachments")
    bad_store = AttachmentStore(bad_data)
    with pytest.raises(AttachmentSecurityError):
        bad_store.add_bytes("room_1", b"hello", filename="a.txt")

    # Symlinked target blob rejected on read
    att_blob = Path(att["storage_path"])
    att_blob.unlink()
    os.symlink(outside_file, att_blob)
    with pytest.raises(AttachmentSecurityError):
        store.read_attachment_bytes(rid, att["attachment_id"])


def test_preview_redacts_secrets_and_neutralizes_markup_css(tmp_path):
    store = AttachmentStore(tmp_path / "data")
    rid = "room_preview"
    fake_api_key = "sk-" + "1234567890" + "abcdefghijklmnop"
    payload = (
        "Authorization: Bearer supersecrettoken1234567890\n"
        f"API_KEY={fake_api_key}\n"
        "<script>alert('xss')</script>\n"
        "<style>body { background: url(https://evil.test/steal.png); width: expression(alert(1)); }</style>\n"
        "@import url('evil.css');\n"
        "<img src=x onerror=alert(1)> javascript:alert(2)\n"
    ).encode("utf-8")

    rec = store.add_bytes(rid, payload, filename="report.txt", mime_type="text/plain")
    preview = rec["preview"]
    low = preview.lower()

    # No secrets leaked
    assert "supersecrettoken1234567890" not in preview
    assert fake_api_key not in preview
    assert "REDACTED" in preview

    # Zero raw HTML tags, script/style tags, javascript: URI, or CSS url()/expression()/@import
    assert "<" not in preview
    assert ">" not in preview
    assert "<script" not in low
    assert "<style" not in low
    assert "<img" not in low
    assert "javascript:" not in low
    assert "url(" not in low
    assert "expression(" not in low
    assert "@import" not in low

    # Direct helper check on obfuscated whitespace scheme
    cleaned = sanitize_preview_text("j a v a s c r i p t :alert(1) url (https://x.test)")
    assert "javascript:" not in cleaned.lower()
    assert "url(" not in cleaned.lower()


def test_foreign_room_and_seat_access_rejected(tmp_path):
    store = AttachmentStore(tmp_path / "data")
    scoped = store.add_bytes("room_a", b"codex-only", filename="private.txt", seat_handle="codex")
    shared = store.add_bytes("room_a", b"room-wide", filename="shared.txt")

    # Owner seat and unscoped room queries succeed
    assert store.get_attachment("room_a", scoped["attachment_id"], seat_handle="codex") is not None
    assert store.read_attachment_bytes("room_a", scoped["attachment_id"], seat_handle="codex") == b"codex-only"
    assert store.get_attachment("room_a", shared["attachment_id"], seat_handle="hermes") is not None

    # Foreign seat access MUST be rejected
    with pytest.raises(AttachmentSecurityError):
        store.get_attachment("room_a", scoped["attachment_id"], seat_handle="hermes")
    with pytest.raises(AttachmentSecurityError):
        store.read_attachment_bytes("room_a", scoped["attachment_id"], seat_handle="hermes")
    with pytest.raises(AttachmentSecurityError):
        store.delete_attachment("room_a", scoped["attachment_id"], seat_handle="hermes")

    # list_attachments filtered by foreign seat omits other seat's scoped attachment
    hermes_list = store.list_attachments("room_a", seat_handle="hermes")
    assert [a["attachment_id"] for a in hermes_list] == [shared["attachment_id"]]

    # Foreign room access MUST NOT expose or delete room_a's attachment
    assert store.get_attachment("room_b", scoped["attachment_id"]) is None
    assert store.list_attachments("room_b") == []
    with pytest.raises(AttachmentNotFoundError):
        store.read_attachment_bytes("room_b", scoped["attachment_id"])
    assert store.delete_attachment("room_b", scoped["attachment_id"]) is False
    # room_a attachment still intact
    assert store.read_attachment_bytes("room_a", scoped["attachment_id"], seat_handle="codex") == b"codex-only"


def test_private_filesystem_permissions(tmp_path):
    data_dir = tmp_path / "data"
    store = AttachmentStore(data_dir)
    rec = store.add_bytes("room_perms", b"secret-ish data", filename="notes.txt")

    attachments_dir = data_dir / "attachments"
    room_dir = attachments_dir / "room_perms"
    blob_file = Path(rec["storage_path"])
    index_file = room_dir / "index.json"

    assert stat.S_IMODE(os.lstat(attachments_dir).st_mode) == 0o700
    assert stat.S_IMODE(os.lstat(room_dir).st_mode) == 0o700
    assert stat.S_IMODE(os.lstat(blob_file).st_mode) == 0o600
    assert stat.S_IMODE(os.lstat(index_file).st_mode) == 0o600


def test_cleanup_room_attachments_cascade_and_no_symlink_follow(tmp_path):
    data_dir = tmp_path / "data"
    store = AttachmentStore(data_dir)

    a1 = store.add_bytes("room_del", b"one", filename="one.txt")
    a2 = store.add_bytes("room_del", b"two", filename="two.txt")
    keep = store.add_bytes("room_keep", b"stay", filename="stay.txt")

    # Plant an adversarial symlink inside room_del pointing to an external survivor file
    survivor = tmp_path / "survivor.txt"
    survivor.write_text("must not be deleted", encoding="utf-8")
    os.symlink(survivor, data_dir / "attachments" / "room_del" / "sneaky_link")

    removed = store.cleanup_room_attachments("room_del")
    assert removed == 2
    assert not (data_dir / "attachments" / "room_del").exists()
    assert not Path(a1["storage_path"]).exists()
    assert not Path(a2["storage_path"]).exists()

    # External symlink target and other room remain untouched
    assert survivor.exists() and survivor.read_text(encoding="utf-8") == "must not be deleted"
    assert store.read_attachment_bytes("room_keep", keep["attachment_id"]) == b"stay"


def test_rollback_set_enabled_false_blocks_uploads_preserves_data(tmp_path):
    store = AttachmentStore(tmp_path / "data")
    rid = "room_rb"

    existing = store.add_bytes(rid, b"authorized user doc", filename="doc.txt")
    ws = tmp_path / "ws"
    ws.mkdir()
    ws_file = ws / "new.txt"
    ws_file.write_text("new upload", encoding="utf-8")

    # Rollback toggle disables new uploads
    assert store.set_enabled(False) is False
    assert store.enabled is False

    with pytest.raises(AttachmentDisabledError):
        store.add_bytes(rid, b"blocked", filename="blocked.txt")
    with pytest.raises(AttachmentDisabledError):
        store.add_from_path(rid, ws_file, workspace_path=ws)

    # Previously authorized user file remains intact and readable
    assert len(store.list_attachments(rid)) == 1
    assert store.get_attachment(rid, existing["attachment_id"]) is not None
    assert store.read_attachment_bytes(rid, existing["attachment_id"]) == b"authorized user doc"

    # Re-enabling restores uploads
    assert store.set_enabled(True) is True
    added = store.add_from_path(rid, ws_file, workspace_path=ws)
    assert added["filename"] == "new.txt"
    assert len(store.list_attachments(rid)) == 2


def test_upload_limit_through_http_and_mcp_worker(tmp_path, monkeypatch):
    import base64
    import http.client
    import json
    from urllib.parse import urlsplit
    from concile.attachments import DEFAULT_MAX_FILE_BYTES
    from concile.event_log import EventLog
    from concile.orchestrator import ConcileOrchestrator
    from concile.worker import WorkerClient, WorkerServer
    from concile_server import ConcileServer

    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log)
    srv = ConcileServer(orch)
    monkeypatch.setattr(srv, "warm_catalog", lambda: None)
    worker = WorkerServer(data_dir=tmp_path, server=srv, http_host="127.0.0.1", http_port=0)
    url = urlsplit(worker.start_background()["http_url"])
    room = log.ensure_room()
    conn = http.client.HTTPConnection(url.hostname, url.port, timeout=15)
    try:
        client = WorkerClient(tmp_path)
        minted = client.call("auth/mint_capability", {})
        conn.request("POST", "/api/session/exchange", json.dumps({"capability": minted["capability"]}),
                     {"Origin": url.geturl().rstrip("/"), "Content-Type": "application/json"})
        exchanged = conn.getresponse()
        cookie = exchanged.getheader("Set-Cookie").split(";", 1)[0]
        proof = json.loads(exchanged.read())["session_proof"]
        assert exchanged.status == 200
        payload = PNG_BYTES + bytes(DEFAULT_MAX_FILE_BYTES - len(PNG_BYTES))
        request = {"name": "concile_app_dispatch", "arguments": {
            "action": "upload_attachment", "room_id": room["room_id"], "filename": "limit.png",
            "mime_type": "image/png", "base64_data": base64.b64encode(payload).decode("ascii")}}
        conn.request("POST", "/api/tool", json.dumps(request),
                     {"Origin": url.geturl().rstrip("/"), "Cookie": cookie, "X-Concile-Proof": proof, "Content-Type": "application/json"})
        response = conn.getresponse()
        result = json.loads(response.read())
        assert response.status == 200 and not result["isError"]
        http_record = result["structuredContent"]["attachment"]
        assert http_record["size_bytes"] == DEFAULT_MAX_FILE_BYTES
        result = client.call("tools/call", request)
        assert not result["isError"]
        assert result["structuredContent"]["attachment"]["attachment_id"] == http_record["attachment_id"]
    finally:
        conn.close()
        worker.stop()


def test_send_resolves_recipient_and_encodes_provider_inputs(tmp_path):
    import base64
    import threading
    from concile.event_log import EventLog
    from concile.orchestrator import ConcileOrchestrator
    from concile_server import ConcileServer

    calls = []
    seen = threading.Event()

    class Recorder:
        def run_turn(self, prompt, **kwargs):
            calls.append(kwargs["attachment_inputs"])
            seen.set()
            return {"thread_id": "fixture", "response": "Read attachment", "transport": "codex_app_server"}

    log = EventLog(tmp_path / "test.db")
    orch = ConcileOrchestrator(event_log=log, codex=Recorder())
    server = ConcileServer(orch)
    try:
        room = log.ensure_room(seat_configs=[{"handle": h, "provider": "codex", "access_mode": "full-access", "enabled": True}
                                                 for h in ("author", "peer")])
        rid = room["room_id"]
        img = orch.attachments.add_bytes(rid, PNG_BYTES, filename="plot.png", seat_handle="author")
        doc = orch.attachments.add_bytes(rid, b"private fixture text", filename="notes.txt")
        args = {"action": "send", "room_id": rid, "prompt": "Read my files",
                "attachment_ids": [doc["attachment_id"], img["attachment_id"]]}
        def send(targets):
            return server.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "concile_app_dispatch", "arguments": {**args, "targets": targets}}})["result"]
        legacy = orch.attachments.add_bytes(rid, b"caf\xe9", filename="legacy.txt")
        good_ids = args["attachment_ids"]
        args["attachment_ids"] = [legacy["attachment_id"]]
        rejected = send(["author"])
        assert rejected["isError"] and "UTF-8" in rejected["content"][0]["text"]
        args["attachment_ids"] = good_ids
        assert send(["author", "peer"])["isError"]
        assert not calls and not log.list_events(rid)
        assert not send(["author"])["isError"]
        assert seen.wait(5)
        assert calls == [[{"type": "text", "text": "notes.txt\nprivate fixture text"},
                          {"type": "image", "url": "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode()}]]
        question = next(e for e in log.list_events(rid) if e["kind"] == "question")
        assert question["metadata"]["attachment_ids"] == args["attachment_ids"]
        assert "private fixture text" not in question["content"]
    finally:
        orch.close()


def test_path_import_rejects_a_short_read_without_storing_partial_bytes(tmp_path, monkeypatch):
    ws = tmp_path / "workspace"
    ws.mkdir()
    fixture = ws / "notes.txt"
    fixture.write_bytes(b"first line\nsecond line\n")
    store = AttachmentStore(tmp_path / "data")
    original_read = os.read
    read_count = 0

    def shortened_read(fd, length):
        nonlocal read_count
        read_count += 1
        return original_read(fd, 5) if read_count == 1 else b""

    monkeypatch.setattr(os, "read", shortened_read)
    with pytest.raises(AttachmentSecurityError, match="changed during import"):
        store.add_from_path("room", fixture, workspace_path=ws)
    assert store.list_attachments("room") == []


def test_path_import_detects_a_replaced_directory_entry(tmp_path, monkeypatch):
    ws = tmp_path / "workspace"
    nested = ws / "revision"
    nested.mkdir(parents=True)
    fixture = nested / "notes.txt"
    fixture.write_bytes(b"chapter draft")
    store = AttachmentStore(tmp_path / "data")
    original_read = os.read

    def read_during_editor_save(fd, length):
        if nested.exists():
            nested.rename(ws / "previous")
        return original_read(fd, length)

    monkeypatch.setattr(os, "read", read_during_editor_save)
    with pytest.raises(AttachmentSecurityError, match="path changed"):
        store.add_from_path("room", fixture, workspace_path=ws)
    assert store.list_attachments("room") == []
