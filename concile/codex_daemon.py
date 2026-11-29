"""RFC 6455 text transport for an explicitly selected private Codex Unix socket."""

from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path
import socket
import stat
import struct
import threading
from typing import Iterator


def socket_identity(path: Path) -> str:
    """Bind recovery to this socket instance in a private directory of the same user."""
    if not path.is_absolute() or path.parent.is_symlink():
        raise ValueError("Codex daemon requires an absolute private Unix socket.")
    # Codex 0.171 publishes a symlink into its per-user private short-socket directory on macOS.
    target = path.resolve(strict=True)
    for directory in (path.parent, target.parent):
        info = directory.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise PermissionError("Codex daemon requires an owned private socket directory.")
    entry, endpoint = path.lstat(), target.stat()
    if entry.st_uid != os.geteuid() or endpoint.st_uid != os.geteuid() or not stat.S_ISSOCK(endpoint.st_mode):
        raise PermissionError("Codex daemon requires an owned Unix socket.")
    material = f"{path.parent.resolve()}/{path.name}:{entry.st_dev}:{entry.st_ino}:{target}:{endpoint.st_dev}:{endpoint.st_ino}:{endpoint.st_ctime_ns}"
    return hashlib.sha256(material.encode()).hexdigest()


class CodexDaemonSocket:
    """A single client connection. Closing it leaves the provider daemon running."""

    _MAX_MESSAGE = 64 * 1024 * 1024

    def __init__(self, path: Path):
        self.identity = socket_identity(path)
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._send_lock = threading.Lock()
        self._stream = self._sock.makefile("rb")
        try:
            self._sock.settimeout(10.0)
            self._sock.connect(str(path))
            if socket_identity(path) != self.identity:
                raise ConnectionError("Codex daemon socket changed during connection.")
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            request = (f"GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                       f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
            self._sock.sendall(request.encode("ascii"))
            if self._stream.readline(4096).split()[:2] != [b"HTTP/1.1", b"101"]:
                raise ConnectionError("Codex daemon refused the WebSocket handshake.")
            headers = {}
            for _ in range(64):
                line = self._stream.readline(4096)
                if line == b"\r\n":
                    break
                name, sep, value = line.partition(b":")
                if not sep or len(line) == 4096:
                    raise ConnectionError("Malformed Codex daemon handshake.")
                headers[name.strip().lower()] = value.strip()
            else:
                raise ConnectionError("Oversized Codex daemon handshake.")
            accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
            if (headers.get(b"sec-websocket-accept") != accept or headers.get(b"upgrade", b"").lower() != b"websocket"
                    or b"upgrade" not in [x.strip().lower() for x in headers.get(b"connection", b"").split(b",")]):
                raise ConnectionError("Codex daemon WebSocket handshake mismatch.")
            self._sock.settimeout(None)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self._stream.close()
        except Exception:
            pass
        try:
            self._sock.close()
        except OSError:
            pass

    def _send(self, opcode: int, payload: bytes) -> None:
        size = len(payload)
        if size > self._MAX_MESSAGE:
            raise ValueError("Codex daemon message too large.")
        if size < 126:
            length = bytes([0x80 | size])
        elif size <= 65535:
            length = b"\xfe" + struct.pack("!H", size)
        else:
            length = b"\xff" + struct.pack("!Q", size)
        mask = os.urandom(4)
        if size == 0:
            encoded = b""
        else:
            mask_rep = (mask * ((size + 3) // 4))[:size]
            encoded = (int.from_bytes(payload, "big") ^ int.from_bytes(mask_rep, "big")).to_bytes(size, "big")
        with self._send_lock:
            self._sock.sendall(bytes([0x80 | opcode]) + length + mask + encoded)

    def write_message(self, text: str) -> None:
        self._send(1, text.encode("utf-8"))

    def _read(self, count: int) -> bytes:
        data = self._stream.read(count)
        if len(data) != count:
            raise EOFError("Codex daemon disconnected.")
        return data

    def messages(self) -> Iterator[str]:
        partial = None
        while True:
            head, length = self._read(2)
            final, opcode = bool(head & 0x80), head & 15
            if head & 0x70 or length & 0x80:
                raise ValueError("Invalid server WebSocket frame.")
            if length == 126:
                length = struct.unpack("!H", self._read(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read(8))[0]
            if opcode >= 8:
                if not final or length > 125:
                    raise ValueError("Invalid WebSocket control frame.")
                payload = self._read(length)
                if opcode == 8:
                    return
                if opcode == 9:
                    self._send(10, payload)
                elif opcode != 10:
                    raise ValueError("Unknown WebSocket control frame.")
                continue
            if opcode == 1 and partial is None:
                partial = bytearray()
            elif opcode != 0 or partial is None:
                raise ValueError("Expected a Codex text message.")
            if len(partial) + length > self._MAX_MESSAGE:
                raise ValueError("Codex daemon message too large.")
            partial.extend(self._read(length))
            if final:
                yield partial.decode("utf-8")
                partial = None
