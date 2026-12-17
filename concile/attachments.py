"""Secure room-scoped file & image attachment store for Concile (Spec v2 P1-C1, Plan C.5).

Pure Python 3.9+ standard library — zero external runtime dependencies.

Security invariants:
- Room-scoped storage under `<data_dir>/attachments/<room_id>/` (`0700` dirs, `0600` files).
- Refuses symlinks on root dir, room dir, target files, and source files (`os.lstat` + `O_NOFOLLOW`).
- Strict MIME allowlist + extension + magic-byte validation (explicitly rejects HTML, SVG, JS, executables).
- Workspace/allowed-dir boundaries, descriptor-relative no-follow traversal and stable file reads.
- Per-file and per-room byte quotas + SHA-256 content deduplication within each room.
- Secret redaction (`redact_text`) + strict HTML/CSS/URI neutralization on text previews.
- Room & optional seat ownership scoping, cascade room cleanup, and safe rollback toggle.
"""

from __future__ import annotations

import base64
from contextlib import ExitStack
import errno
import hashlib
import html
import json
import mimetypes
import os
import re
import stat
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from concile.log import get_logger
from concile.redaction import (
    normalize_seat_handle,
    redact_nested,
    redact_text,
    validate_id,
)

logger = get_logger(__name__)

DEFAULT_MAX_FILE_BYTES = 10 * 1024 * 1024
DEFAULT_MAX_ROOM_BYTES = 50_000_000
DEFAULT_PREVIEW_CHARS = 400
_MAX_PREVIEW_SCAN_BYTES = 16_384

ALLOWED_MIME_TYPES = frozenset({
    "text/plain",
    "text/markdown",
    "text/csv",
    "application/json",
    "application/pdf",
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
})

TEXT_PREVIEW_MIME_TYPES = frozenset({
    "text/plain",
    "text/markdown",
    "text/csv",
    "application/json",
})

DISALLOWED_MIME_TYPES = frozenset({
    "text/html",
    "application/xhtml+xml",
    "image/svg+xml",
    "application/javascript",
    "text/javascript",
    "application/ecmascript",
    "text/css",
    "application/xml",
    "text/xml",
    "application/x-executable",
    "application/x-mach-binary",
    "application/x-elf",
    "application/x-dosexec",
    "application/x-msdownload",
    "application/x-sh",
    "text/x-shellscript",
})

_EXT_TO_ALLOWED_MIME: Dict[str, str] = {
    ".txt": "text/plain",
    ".log": "text/plain",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".csv": "text/csv",
    ".json": "application/json",
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

_DISALLOWED_EXTENSIONS = frozenset({
    ".html",
    ".htm",
    ".xhtml",
    ".shtml",
    ".svg",
    ".svgz",
    ".js",
    ".mjs",
    ".cjs",
    ".css",
    ".xml",
    ".xsl",
    ".xslt",
    ".exe",
    ".dll",
    ".so",
    ".dylib",
    ".bin",
    ".elf",
    ".com",
    ".msi",
    ".dmg",
    ".pkg",
    ".app",
    ".sh",
    ".bash",
    ".zsh",
    ".bat",
    ".cmd",
    ".ps1",
    ".vbs",
    ".scr",
    ".jar",
    ".wasm",
})

_EXEC_MAGIC_PREFIXES: Tuple[bytes, ...] = (
    b"\x7fELF",              # ELF executable/library
    b"\xcf\xfa\xed\xfe",     # Mach-O 64-bit little-endian
    b"\xfe\xed\xfa\xcf",     # Mach-O 64-bit big-endian
    b"\xce\xfa\xed\xfe",     # Mach-O 32-bit little-endian
    b"\xfe\xed\xfa\xce",     # Mach-O 32-bit big-endian
    b"\xca\xfe\xba\xbe",     # Mach-O universal / Java class
    b"\x00asm",              # WebAssembly binary
)

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_INDEX_FILENAME = "index.json"
_UNSAFE_FILENAME_CHARS_RE = re.compile(r"[^A-Za-z0-9._ -]+")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SCHEME_JS_RE = re.compile(r"(?i)(?:j\s*a\s*v\s*a|v\s*b)\s*s\s*c\s*r\s*i\s*p\s*t\s*:")
_SCHEME_DATA_RE = re.compile(r"(?i)\bdata\s*:\s*[a-z0-9/+.-]+")
_CSS_URL_RE = re.compile(r"(?i)\burl\s*\([^)]*\)")
_CSS_URL_OPEN_RE = re.compile(r"(?i)\burl\s*\(")
_CSS_EXPR_RE = re.compile(r"(?i)\bexpression\s*\([^)]*\)")
_CSS_EXPR_OPEN_RE = re.compile(r"(?i)\bexpression\s*\(")
_CSS_IMPORT_RE = re.compile(r"(?i)@import\b")


class AttachmentError(RuntimeError):
    """Base error for Concile attachment operations."""


class AttachmentDisabledError(AttachmentError):
    """Raised when uploads are attempted while attachment ingestion is disabled (rollback mode)."""


class AttachmentSecurityError(AttachmentError, PermissionError):
    """Raised on symlink/TOCTOU violations, workspace boundary escapes, or foreign seat/room access."""


class AttachmentValidationError(AttachmentError, ValueError):
    """Raised on invalid identifiers, filenames, disallowed MIME types, or magic-byte mismatches."""


class AttachmentQuotaError(AttachmentError, ValueError):
    """Raised when an upload exceeds `max_file_bytes` or `max_room_bytes`."""


class AttachmentNotFoundError(AttachmentError, FileNotFoundError):
    """Raised when a requested attachment does not exist in the specified room."""


def sanitize_filename(raw: str, *, max_length: int = 128) -> str:
    """Strip path traversal, control characters, and HTML/markup characters from a filename."""
    text = str(raw or "").replace("\x00", "").strip()
    if not text:
        raise AttachmentValidationError("Attachment `filename` must be non-empty.")
    # Normalize both slash styles and take only the final basename segment.
    parts = [p for p in text.replace("\\", "/").split("/") if p]
    if not parts:
        raise AttachmentValidationError(f"Invalid attachment filename: {raw!r}")
    base = parts[-1].strip()
    if base in (".", ".."):
        raise AttachmentValidationError(f"Path traversal filename rejected: {raw!r}")
    # Remove any embedded traversal sequences and unsafe/markup characters.
    while ".." in base:
        base = base.replace("..", "_")
    base = _CONTROL_CHARS_RE.sub("", base)
    base = _UNSAFE_FILENAME_CHARS_RE.sub("_", base).strip(" .")
    if not base or base in (".", ".."):
        raise AttachmentValidationError(f"Invalid attachment filename after sanitization: {raw!r}")
    if len(base) > max_length:
        stem, ext = os.path.splitext(base)
        ext = ext[:16]
        keep = max(1, max_length - len(ext))
        base = (stem[:keep].rstrip(" .") or "file") + ext
    return base


def sanitize_preview_text(raw_text: str, *, max_chars: int = DEFAULT_PREVIEW_CHARS) -> str:
    """Redact secrets and neutralize HTML/CSS/URI injection vectors for preview metadata.

    Guarantees that the returned preview contains no raw `<script>`, `<style>`, raw HTML tags,
    `javascript:`/`vbscript:`/`data:` URIs, CSS `url(...)`/`expression(...)`, or unredacted secrets.
    """
    if not raw_text:
        return ""
    cleaned = _CONTROL_CHARS_RE.sub("", str(raw_text))
    # 1. Scrub credentials BEFORE escaping so secret patterns match reliably.
    cleaned = redact_text(cleaned)
    # 2. Neutralize dangerous URI schemes and CSS injection constructs.
    cleaned = _SCHEME_JS_RE.sub("[blocked-scheme]:", cleaned)
    cleaned = _SCHEME_DATA_RE.sub("[blocked-data-uri]", cleaned)
    cleaned = _CSS_URL_RE.sub("[blocked-css-url]", cleaned)
    cleaned = _CSS_URL_OPEN_RE.sub("[blocked-css-url](", cleaned)
    cleaned = _CSS_EXPR_RE.sub("[blocked-css-expr]", cleaned)
    cleaned = _CSS_EXPR_OPEN_RE.sub("[blocked-css-expr](", cleaned)
    cleaned = _CSS_IMPORT_RE.sub("[blocked-css-import]", cleaned)
    # 3. Truncate before HTML escaping so entities are never split mid-token.
    limit = max(32, int(max_chars))
    if len(cleaned) > limit:
        cleaned = cleaned[:limit].rstrip() + "..."
    # 4. Escape all HTML/markup characters strictly (`<`, `>`, `&`, `"`, `'`).
    return html.escape(cleaned, quote=True)


def _normalize_mime(raw_mime: Optional[str], filename: str) -> str:
    ext = os.path.splitext(filename)[1].lower()
    if ext in _DISALLOWED_EXTENSIONS:
        raise AttachmentValidationError(f"Disallowed attachment file extension: {ext!r}")

    if raw_mime is not None and str(raw_mime).strip():
        mime = str(raw_mime).split(";", 1)[0].strip().lower()
    else:
        mime = _EXT_TO_ALLOWED_MIME.get(ext, "")
        if not mime:
            guessed, _ = mimetypes.guess_type(filename)
            mime = (guessed or "").strip().lower()

    if mime in DISALLOWED_MIME_TYPES or mime not in ALLOWED_MIME_TYPES:
        raise AttachmentValidationError(
            f"Disallowed or unsupported MIME type: {mime or 'unknown'!r}. "
            f"Allowed: {sorted(ALLOWED_MIME_TYPES)}"
        )
    return mime


def _validate_content_for_mime(data: bytes, mime_type: str) -> None:
    head = data[:512]
    # Reject known executable binaries regardless of claimed MIME type.
    for magic in _EXEC_MAGIC_PREFIXES:
        if head.startswith(magic):
            raise AttachmentValidationError("Executable binary content is not allowed.")
    if head.startswith(b"MZ") and b"\x00" in head:
        raise AttachmentValidationError("PE/DOS executable content is not allowed.")

    if mime_type == "image/png":
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise AttachmentValidationError("Content does not match image/png signature.")
    elif mime_type == "image/jpeg":
        if not data.startswith(b"\xff\xd8\xff"):
            raise AttachmentValidationError("Content does not match image/jpeg signature.")
    elif mime_type == "image/gif":
        if not (data.startswith(b"GIF87a") or data.startswith(b"GIF89a")):
            raise AttachmentValidationError("Content does not match image/gif signature.")
    elif mime_type == "image/webp":
        if not (len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"):
            raise AttachmentValidationError("Content does not match image/webp signature.")
    elif mime_type == "application/pdf":
        if not data.startswith(b"%PDF-"):
            raise AttachmentValidationError("Content does not match application/pdf signature.")
    elif mime_type in TEXT_PREVIEW_MIME_TYPES:
        if b"\x00" in data[:8192]:
            raise AttachmentValidationError(f"Binary NUL bytes are not allowed in {mime_type!r}.")


def _assert_not_symlink(path: Path, *, label: str) -> Optional[os.stat_result]:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise AttachmentSecurityError(f"Unable to inspect {label} ({path}): {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise AttachmentSecurityError(f"Refusing symlink for {label}: {path}")
    return st


def _ensure_private_dir(path: Path, *, label: str) -> None:
    st = _assert_not_symlink(path, label=label)
    if st is None:
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
        st = _assert_not_symlink(path, label=label)
    if st is None or not stat.S_ISDIR(st.st_mode):
        raise AttachmentSecurityError(f"Expected real directory for {label}: {path}")
    try:
        os.chmod(path, 0o700)
    except OSError:
        logger.debug("could not tighten attachment directory permissions", exc_info=True)


def _open_nofollow_read(path: Path, *, label: str) -> int:
    _assert_not_symlink(path, label=label)
    try:
        fd = os.open(str(path), os.O_RDONLY | _O_NOFOLLOW)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, getattr(errno, "EMLINK", errno.ELOOP)):
            raise AttachmentSecurityError(f"Refusing symlink on open ({label}): {path}") from exc
        if exc.errno == errno.ENOENT:
            raise
        raise AttachmentSecurityError(f"Failed to open {label} safely ({path}): {exc}") from exc
    # The fd is closed in exactly one place (the handler below). Closing it twice is dangerous in a
    # threaded process: another thread may already have been handed the same fd number.
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise AttachmentSecurityError(f"Refusing non-regular file for {label}: {path}")
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            logger.debug("could not close an attachment read descriptor", exc_info=True)
        raise
    return fd


def _write_private_file_atomic(target: Path, data: bytes, *, label: str) -> None:
    _assert_not_symlink(target, label=label)
    parent = target.parent
    _assert_not_symlink(parent, label=f"{label} parent dir")
    tmp_path = parent / f".tmp_{uuid.uuid4().hex}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW
    try:
        fd = os.open(str(tmp_path), flags, 0o600)
    except OSError as exc:
        raise AttachmentSecurityError(f"Failed to create private temp file for {label}: {exc}") from exc
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            logger.debug("could not set attachment file permissions on the descriptor", exc_info=True)
        view = memoryview(data)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("Short write while persisting attachment")
            written += n
        os.fsync(fd)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            logger.debug("could not close an attachment write descriptor", exc_info=True)
        try:
            os.unlink(tmp_path)
        except OSError:
            logger.debug("could not remove a temporary attachment file", exc_info=True)
        raise
    else:
        os.close(fd)

    # Re-check target immediately before atomic replace to narrow TOCTOU.
    try:
        _assert_not_symlink(target, label=label)
        os.replace(tmp_path, target)
        try:
            os.chmod(target, 0o600)
        except OSError:
            logger.debug("could not set attachment file permissions", exc_info=True)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            logger.debug("could not remove a temporary attachment file", exc_info=True)
        raise


def _source_path(path: Path) -> Path:
    path = path.absolute()
    if ".." in path.parts:
        raise AttachmentSecurityError("Parent traversal is not permitted in attachment paths.")
    # macOS exposes these system directories under both spellings. Only map the
    # known root-owned link to its fixed target; never resolve user-controlled links.
    if sys.platform == "darwin" and len(path.parts) > 1 and path.parts[1] in ("tmp", "var", "etc"):
        prefix = Path("/") / path.parts[1]
        expected = "private/" + path.parts[1]
        info = prefix.lstat()
        if stat.S_ISLNK(info.st_mode) and info.st_uid == 0 and os.readlink(prefix) in (expected, "/" + expected):
            return Path("/private", *path.parts[1:])
    return path


def _read_source_file(path: Path, limit: int) -> bytes:
    """Read a complete, stable regular file through pinned directory descriptors."""
    if not _O_NOFOLLOW or not hasattr(os, "O_DIRECTORY"):
        raise AttachmentSecurityError("This platform lacks no-follow directory opens.")
    flags = os.O_RDONLY | os.O_DIRECTORY | _O_NOFOLLOW
    with ExitStack() as opened:
        parent = os.open("/", flags)
        opened.callback(os.close, parent)
        entries = []
        components = path.parts[1:]
        for index, part in enumerate(components):
            directory = index < len(components) - 1
            expected = os.stat(part, dir_fd=parent, follow_symlinks=False)
            valid_type = stat.S_ISDIR if directory else stat.S_ISREG
            if not valid_type(expected.st_mode):
                raise AttachmentSecurityError("Attachment import requires real directories and a regular file.")
            try:
                fd = os.open(part, flags if directory else os.O_RDONLY | os.O_NONBLOCK | _O_NOFOLLOW, dir_fd=parent)
            except OSError as exc:
                raise AttachmentSecurityError("Attachment source changed before it could be opened.") from exc
            opened.callback(os.close, fd)
            actual = os.fstat(fd)
            if not os.path.samestat(expected, actual) or not valid_type(actual.st_mode):
                raise AttachmentSecurityError("Attachment path identity changed during open.")
            entries.append((parent, part, actual))
            parent = fd

        before = entries[-1][2]
        if before.st_size > limit:
            raise AttachmentQuotaError(f"Attachment {path.name!r} exceeds max_file_bytes ({limit}).")
        data = bytearray()
        while len(data) <= before.st_size:
            chunk = os.read(fd, min(65536, before.st_size + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        after = os.fstat(fd)
        if (len(data) != before.st_size or after.st_size != before.st_size or
                after.st_mtime_ns != before.st_mtime_ns or after.st_ctime_ns != before.st_ctime_ns):
            raise AttachmentSecurityError("Attachment contents changed during import.")
        for parent, part, actual in entries:
            try:
                current = os.stat(part, dir_fd=parent, follow_symlinks=False)
            except OSError as exc:
                raise AttachmentSecurityError("Attachment path changed during import.") from exc
            if not os.path.samestat(actual, current):
                raise AttachmentSecurityError("Attachment path identity changed during import.")
        return bytes(data)


class AttachmentStore:
    """Secure, room-scoped, content-deduplicated local attachment storage."""

    def __init__(
        self,
        data_dir: Union[str, Path],
        *,
        max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
        max_room_bytes: int = DEFAULT_MAX_ROOM_BYTES,
        enabled: bool = True,
    ) -> None:
        if int(max_file_bytes) <= 0:
            raise ValueError("`max_file_bytes` must be > 0.")
        if int(max_room_bytes) <= 0:
            raise ValueError("`max_room_bytes` must be > 0.")
        self.data_dir = Path(data_dir).expanduser()
        self.root_dir = self.data_dir / "attachments"
        self.max_file_bytes = int(max_file_bytes)
        self.max_room_bytes = int(max_room_bytes)
        self._lock = threading.RLock()
        self._enabled = bool(enabled)

    # ------------------------------------------------------------------ rollback toggle

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def is_enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def set_enabled(self, enabled: bool) -> bool:
        """Toggle upload ingestion. Disabling blocks new uploads while keeping existing files readable."""
        with self._lock:
            self._enabled = bool(enabled)
            return self._enabled

    # ------------------------------------------------------------------ storage helpers

    def _validate_room_id(self, room_id: str) -> str:
        try:
            rid = validate_id(room_id, "room_id")
        except ValueError as exc:
            raise AttachmentValidationError(str(exc)) from exc
        if not rid:
            raise AttachmentValidationError("`room_id` is required.")
        return rid

    def _validate_attachment_id(self, attachment_id: str) -> str:
        try:
            aid = validate_id(attachment_id, "attachment_id")
        except ValueError as exc:
            raise AttachmentValidationError(str(exc)) from exc
        if not aid:
            raise AttachmentValidationError("`attachment_id` is required.")
        return aid

    def _validate_seat(self, seat_handle: Optional[str]) -> str:
        if seat_handle is None or not str(seat_handle).strip():
            return ""
        try:
            return normalize_seat_handle(seat_handle)
        except ValueError as exc:
            raise AttachmentValidationError(str(exc)) from exc

    def _ensure_room_dir(self, room_id: str) -> Path:
        _assert_not_symlink(self.data_dir, label="data_dir")
        if not self.data_dir.exists():
            self.data_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(self.data_dir, 0o700)
            except OSError:
                logger.debug("could not tighten data directory permissions", exc_info=True)
        _ensure_private_dir(self.data_dir, label="data_dir")
        _ensure_private_dir(self.root_dir, label="attachments root_dir")
        room_dir = self.root_dir / room_id
        _ensure_private_dir(room_dir, label=f"room_dir ({room_id})")
        return room_dir

    def _existing_room_dir(self, room_id: str) -> Optional[Path]:
        """Validate each existing component once. A missing parent implies no room index."""
        st_data = _assert_not_symlink(self.data_dir, label="data_dir")
        if st_data is None:
            return None
        if not stat.S_ISDIR(st_data.st_mode):
            raise AttachmentSecurityError(f"data_dir is not a directory: {self.data_dir}")
        st_root = _assert_not_symlink(self.root_dir, label="attachments root_dir")
        if st_root is None:
            return None
        if not stat.S_ISDIR(st_root.st_mode):
            raise AttachmentSecurityError(f"attachments root_dir is not a directory: {self.root_dir}")
        room_dir = self.root_dir / room_id
        st_room = _assert_not_symlink(room_dir, label=f"room_dir ({room_id})")
        if st_room is None:
            return None
        if not stat.S_ISDIR(st_room.st_mode):
            raise AttachmentSecurityError(f"room_dir is not a directory: {room_dir}")
        return room_dir

    def _read_index_locked(self, room_dir: Path, *, strict: bool = True) -> List[Dict[str, Any]]:
        """Read the room index.

        A corrupt index fails closed (``AttachmentSecurityError``) instead of being treated as
        empty: otherwise the next write would silently replace all prior metadata, orphan the
        blobs and reset quota accounting. ``strict=False`` is only used by the cascade delete,
        which removes the whole room directory anyway.
        """
        idx_path = room_dir / _INDEX_FILENAME
        st = _assert_not_symlink(idx_path, label="attachment index")
        if st is None:
            return []
        try:
            fd = _open_nofollow_read(idx_path, label="attachment index")
        except FileNotFoundError:
            return []
        try:
            with os.fdopen(fd, "rb") as fh:
                raw = fh.read()
        except OSError as exc:
            raise AttachmentSecurityError(f"Failed to read attachment index: {exc}") from exc
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            parsed = None
        if isinstance(parsed, dict) and isinstance(parsed.get("attachments"), list):
            return [dict(item) for item in parsed["attachments"] if isinstance(item, dict)]
        if not strict:
            return []
        logger.error("attachment index is corrupt; refusing to overwrite it: %s", idx_path)
        raise AttachmentSecurityError(
            f"Attachment index is corrupt ({idx_path}); refusing to overwrite existing metadata. "
            "Repair or remove the index file manually."
        )

    def _write_index_locked(self, room_dir: Path, items: List[Dict[str, Any]]) -> None:
        idx_path = room_dir / _INDEX_FILENAME
        payload = json.dumps({"version": 1, "attachments": redact_nested(items)}, ensure_ascii=False, indent=2).encode("utf-8")
        _write_private_file_atomic(idx_path, payload, label="attachment index")

    @staticmethod
    def _unique_room_bytes(items: Sequence[Dict[str, Any]]) -> int:
        seen_blobs: Dict[str, int] = {}
        for item in items:
            bname = str(item.get("blob_name") or "")
            if bname and bname not in seen_blobs:
                try:
                    seen_blobs[bname] = max(0, int(item.get("size_bytes") or 0))
                except (TypeError, ValueError):
                    seen_blobs[bname] = 0
        return sum(seen_blobs.values())

    def _public_record(self, room_dir: Path, item: Dict[str, Any], *, deduplicated: Optional[bool] = None) -> Dict[str, Any]:
        blob_name = str(item.get("blob_name") or "")
        out = {
            "attachment_id": str(item.get("attachment_id") or ""),
            "room_id": str(item.get("room_id") or ""),
            "seat_handle": str(item.get("seat_handle") or ""),
            "filename": str(item.get("filename") or ""),
            "mime_type": str(item.get("mime_type") or ""),
            "size_bytes": int(item.get("size_bytes") or 0),
            "sha256": str(item.get("sha256") or ""),
            "blob_name": blob_name,
            "storage_path": str(room_dir / blob_name) if blob_name else "",
            "preview": str(item.get("preview") or ""),
            "created_at": float(item.get("created_at") or 0.0),
            "deduplicated": bool(item.get("deduplicated", False)) if deduplicated is None else bool(deduplicated),
        }
        return out

    # ------------------------------------------------------------------ public API

    def room_usage_bytes(self, room_id: str) -> int:
        rid = self._validate_room_id(room_id)
        with self._lock:
            room_dir = self._existing_room_dir(rid)
            if room_dir is None:
                return 0
            items = self._read_index_locked(room_dir)
            return self._unique_room_bytes(items)

    def add_bytes(
        self,
        room_id: str,
        data: bytes,
        *,
        filename: str,
        mime_type: Optional[str] = None,
        seat_handle: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Validate, deduplicate, and store an attachment under `<data_dir>/attachments/<room_id>/`."""
        if not self.is_enabled():
            raise AttachmentDisabledError("Attachment uploads are disabled.")
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise AttachmentValidationError("Attachment `data` must be bytes.")
        raw_bytes = bytes(data)
        rid = self._validate_room_id(room_id)
        seat = self._validate_seat(seat_handle)
        clean_filename = sanitize_filename(filename)
        clean_mime = _normalize_mime(mime_type, clean_filename)

        size_bytes = len(raw_bytes)
        if size_bytes > self.max_file_bytes:
            raise AttachmentQuotaError(
                f"Attachment {clean_filename!r} ({size_bytes} bytes) exceeds max_file_bytes ({self.max_file_bytes})."
            )
        _validate_content_for_mime(raw_bytes, clean_mime)

        sha256 = hashlib.sha256(raw_bytes).hexdigest()
        blob_name = f"{sha256}.blob"
        preview = ""
        if clean_mime in TEXT_PREVIEW_MIME_TYPES:
            decoded = raw_bytes[:_MAX_PREVIEW_SCAN_BYTES].decode("utf-8", errors="replace")
            preview = sanitize_preview_text(decoded)

        with self._lock:
            if not self.is_enabled():
                raise AttachmentDisabledError("Attachment uploads are disabled.")
            room_dir = self._ensure_room_dir(rid)
            items = self._read_index_locked(room_dir)
            blob_path = room_dir / blob_name
            blob_st = _assert_not_symlink(blob_path, label="attachment blob")

            # Same room + same SHA-256 + same seat scope + same MIME -> return deduplicated record.
            for existing in items:
                if (
                    existing.get("sha256") == sha256
                    and existing.get("seat_handle", "") == seat
                    and existing.get("mime_type") == clean_mime
                ):
                    if blob_st is None:
                        _write_private_file_atomic(blob_path, raw_bytes, label="attachment blob")
                    return self._public_record(room_dir, existing, deduplicated=True)

            # Check whether another entry in the room already stores this exact blob.
            blob_exists_in_room = any(existing.get("blob_name") == blob_name for existing in items)
            if not blob_exists_in_room:
                used = self._unique_room_bytes(items)
                if used + size_bytes > self.max_room_bytes:
                    raise AttachmentQuotaError(
                        f"Room {rid!r} attachment quota exceeded: {used} + {size_bytes} > {self.max_room_bytes} bytes."
                    )
                _write_private_file_atomic(blob_path, raw_bytes, label="attachment blob")
            elif blob_st is None:
                _write_private_file_atomic(blob_path, raw_bytes, label="attachment blob")

            now = time.time()
            record: Dict[str, Any] = {
                "attachment_id": f"att_{uuid.uuid4().hex[:10]}",
                "room_id": rid,
                "seat_handle": seat,
                "filename": clean_filename,
                "mime_type": clean_mime,
                "size_bytes": size_bytes,
                "sha256": sha256,
                "blob_name": blob_name,
                "preview": preview,
                "created_at": now,
                "deduplicated": bool(blob_exists_in_room),
            }
            items.append(record)
            self._write_index_locked(room_dir, items)
            return self._public_record(room_dir, record, deduplicated=bool(blob_exists_in_room))

    def add_from_path(
        self,
        room_id: str,
        path: Union[str, Path],
        *,
        workspace_path: Optional[Union[str, Path]] = None,
        allowed_dirs: Optional[Sequence[Union[str, Path]]] = None,
        mime_type: Optional[str] = None,
        filename: Optional[str] = None,
        seat_handle: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Attach a local file after enforcing symlink refusal and canonical workspace boundary checks."""
        if not self.is_enabled():
            raise AttachmentDisabledError("Attachment uploads are disabled.")
        self._validate_room_id(room_id)
        self._validate_seat(seat_handle)

        raw_roots: List[Path] = []
        if workspace_path is not None and str(workspace_path).strip():
            raw_roots.append(Path(workspace_path).expanduser())
        for d in allowed_dirs or ():
            if d is not None and str(d).strip():
                raw_roots.append(Path(d).expanduser())
        if not raw_roots:
            raise AttachmentSecurityError(
                "Refusing local file attachment without an explicit `workspace_path` or `allowed_dirs` boundary."
            )

        src = Path(path).expanduser()
        if not src.is_absolute():
            src = raw_roots[0] / src
        src = _source_path(src)
        if not any(_source_path(root) in src.parents for root in raw_roots):
            raise AttachmentSecurityError("Source path is outside allowed workspace/directories.")
        data = _read_source_file(src, self.max_file_bytes)

        return self.add_bytes(
            room_id,
            data,
            filename=filename or src.name,
            mime_type=mime_type,
            seat_handle=seat_handle,
        )

    def list_attachments(
        self,
        room_id: str,
        *,
        seat_handle: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        rid = self._validate_room_id(room_id)
        seat = self._validate_seat(seat_handle) if seat_handle is not None else None
        with self._lock:
            room_dir = self._existing_room_dir(rid)
            if room_dir is None:
                return []
            items = self._read_index_locked(room_dir)
            out: List[Dict[str, Any]] = []
            for item in items:
                if str(item.get("room_id") or "") != rid:
                    continue
                item_seat = str(item.get("seat_handle") or "")
                if seat is not None and item_seat and item_seat != seat:
                    continue
                out.append(self._public_record(room_dir, item))
            return out

    def get_attachment(
        self,
        room_id: str,
        attachment_id: str,
        *,
        seat_handle: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        rid = self._validate_room_id(room_id)
        aid = self._validate_attachment_id(attachment_id)
        req_seat = self._validate_seat(seat_handle) if seat_handle is not None else None
        with self._lock:
            room_dir = self._existing_room_dir(rid)
            if room_dir is None:
                return None
            items = self._read_index_locked(room_dir)
            for item in items:
                if str(item.get("attachment_id") or "") != aid:
                    continue
                if str(item.get("room_id") or "") != rid:
                    raise AttachmentSecurityError(
                        f"Attachment {aid!r} room mismatch for room {rid!r}."
                    )
                item_seat = str(item.get("seat_handle") or "")
                if item_seat and req_seat is not None and req_seat != item_seat:
                    raise AttachmentSecurityError(
                        f"Attachment {aid!r} is scoped to seat @{item_seat}, refusing access by @{req_seat}."
                    )
                return self._public_record(room_dir, item)
            return None

    def read_attachment_bytes(
        self,
        room_id: str,
        attachment_id: str,
        *,
        seat_handle: Optional[str] = None,
    ) -> bytes:
        rid = self._validate_room_id(room_id)
        aid = self._validate_attachment_id(attachment_id)
        with self._lock:
            record = self.get_attachment(rid, aid, seat_handle=seat_handle)
            if record is None:
                raise AttachmentNotFoundError(
                    f"Attachment {aid!r} not found in room {rid!r}."
                )
            blob_name = str(record.get("blob_name") or "")
            if not blob_name or "/" in blob_name or "\\" in blob_name or ".." in blob_name:
                raise AttachmentSecurityError(f"Invalid stored blob name for attachment {aid!r}.")
            room_dir = self._existing_room_dir(rid)
            if room_dir is None:
                raise AttachmentNotFoundError(f"Stored blob missing for attachment {aid!r}.")
            blob_path = room_dir / blob_name
            try:
                fd = _open_nofollow_read(blob_path, label="stored attachment blob")
            except FileNotFoundError as exc:
                raise AttachmentNotFoundError(f"Stored blob missing for attachment {aid!r}.") from exc
            fd_owned = True
            try:
                fst = os.fstat(fd)
                if fst.st_size > self.max_file_bytes:
                    raise AttachmentQuotaError(
                        f"Stored attachment {aid!r} exceeds max_file_bytes ({self.max_file_bytes})."
                    )
                fd_owned = False
                with os.fdopen(fd, "rb") as fh:
                    data = fh.read(self.max_file_bytes + 1)
                if len(data) != record["size_bytes"] or hashlib.sha256(data).hexdigest() != record["sha256"]:
                    raise AttachmentSecurityError("Stored attachment changed after upload.")
                return data
            except BaseException:
                if fd_owned:
                    try:
                        os.close(fd)
                    except OSError:
                        logger.debug("could not close an attachment read descriptor", exc_info=True)
                raise

    def codex_inputs(self, room_id: str, ids: Sequence[str], seats: Sequence[str]) -> List[Dict[str, str]]:
        """Resolve all recipients before exposing any attachment to a turn."""
        from concile.i18n import t
        if ids and not seats:
            raise AttachmentValidationError(t("attachment.target"))
        inputs = []
        total_bytes = 0
        for aid in dict.fromkeys(ids):
            for seat in seats:
                record = self.get_attachment(room_id, aid, seat_handle=seat)
                if record is None:
                    raise AttachmentNotFoundError(t("attachment.missing", attachment=aid))
            data = self.read_attachment_bytes(room_id, aid, seat_handle=seats[0])
            total_bytes += len(data)
            if total_bytes > self.max_room_bytes:
                raise AttachmentQuotaError(t("attachment.total_limit"))
            mime = record["mime_type"]
            if mime in TEXT_PREVIEW_MIME_TYPES:
                try:
                    content = redact_text(data.decode("utf-8"))
                except UnicodeDecodeError as exc:
                    raise AttachmentValidationError(t("attachment.invalid_utf8", filename=record["filename"])) from exc
                inputs.append({"type": "text", "text": f"{record['filename']}\n{content}"})
            elif mime.startswith("image/"):
                encoded = base64.b64encode(data).decode("ascii")
                inputs.append({"type": "image", "url": f"data:{mime};base64,{encoded}"})
            else:
                raise AttachmentValidationError(t("attachment.unsupported_mime", mime=mime))
        return inputs

    def delete_attachment(
        self,
        room_id: str,
        attachment_id: str,
        *,
        seat_handle: Optional[str] = None,
    ) -> bool:
        rid = self._validate_room_id(room_id)
        aid = self._validate_attachment_id(attachment_id)
        req_seat = self._validate_seat(seat_handle) if seat_handle is not None else None
        with self._lock:
            room_dir = self._existing_room_dir(rid)
            if room_dir is None:
                return False
            items = self._read_index_locked(room_dir)
            target_item: Optional[Dict[str, Any]] = None
            remaining: List[Dict[str, Any]] = []
            for item in items:
                if str(item.get("attachment_id") or "") == aid:
                    item_seat = str(item.get("seat_handle") or "")
                    if item_seat and req_seat is not None and req_seat != item_seat:
                        raise AttachmentSecurityError(
                            f"Attachment {aid!r} is scoped to seat @{item_seat}, refusing delete by @{req_seat}."
                        )
                    target_item = item
                else:
                    remaining.append(item)
            if target_item is None:
                return False

            self._write_index_locked(room_dir, remaining)
            blob_name = str(target_item.get("blob_name") or "")
            if blob_name and not any(str(x.get("blob_name") or "") == blob_name for x in remaining):
                if "/" not in blob_name and "\\" not in blob_name and ".." not in blob_name:
                    blob_path = room_dir / blob_name
                    st = _assert_not_symlink(blob_path, label="stored attachment blob")
                    if st is not None:
                        try:
                            os.unlink(blob_path)
                        except FileNotFoundError:
                            pass
            return True

    def cleanup_room_attachments(self, room_id: str) -> int:
        """Cascade-delete all attachments and directory for `room_id` without following symlinks."""
        rid = self._validate_room_id(room_id)
        with self._lock:
            room_dir = self._existing_room_dir(rid)
            if room_dir is None:
                return 0
            items = self._read_index_locked(room_dir, strict=False)
            removed_count = len(items)
            # Remove entries safely without following any symlinks.
            def _unlink_tree_nofollow(directory: Path) -> None:
                for entry in os.scandir(directory):
                    epath = Path(entry.path)
                    try:
                        st = os.lstat(epath)
                        if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                            _unlink_tree_nofollow(epath)
                            os.rmdir(epath)
                        else:
                            os.unlink(epath)
                    except FileNotFoundError:
                        pass

            _unlink_tree_nofollow(room_dir)
            try:
                os.rmdir(room_dir)
            except FileNotFoundError:
                pass
            return removed_count
