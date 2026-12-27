"""Open a saved chat link in a fixed macOS viewer on the local desktop."""

from __future__ import annotations

import re
import stat
import sys
from pathlib import Path
from subprocess import CalledProcessError, DEVNULL, TimeoutExpired, run
from urllib.parse import unquote

from concile.i18n import t

IS_MAC = sys.platform == "darwin"
_VIEWERS = {
    **dict.fromkeys((".html", ".htm"), "/Applications/Safari.app"),
    **dict.fromkeys((".mp4", ".mov", ".m4v"), "/System/Applications/QuickTime Player.app"),
    **dict.fromkeys((".md", ".txt"), "/System/Applications/TextEdit.app"),
    **dict.fromkeys((".pdf", ".png", ".jpg", ".jpeg"), "/System/Applications/Preview.app"),
}


class ChatFileError(ValueError):
    """A rejected link or an unsuccessful handoff to the desktop."""


def open_chat_file(workspace: str, content: str, uri: str) -> None:
    """Only accept explicit local Markdown destinations from this room's saved message."""
    if not IS_MAC:
        raise ChatFileError(t("dispatch.file.platform"))
    denied = ChatFileError(t("dispatch.file.unavailable"))
    # Keep the displayed and opened paths identical. Never treat a file authority as local.
    if not re.match(r"^file:///(?!/)", uri, re.I) or re.search(r"%(?![0-9a-f]{2})|%2f", uri, re.I):
        raise denied
    # A Markdown destination may be followed by a link title. Match the whole destination.
    title = r'''(?:\s+(?:"[^"\n]*"|'[^'\n]*'|\([^()\n]*\)))?'''
    if not workspace or (f"<{uri}>" not in content and
                         not re.search(r"\]\(\s*" + re.escape(uri) + title + r"\s*\)", content)):
        raise denied
    try:
        raw = unquote(re.split(r"[?#]", uri[7:], maxsplit=1)[0], errors="strict")
        path = Path(raw)
        root = Path(workspace)
        viewer = _VIEWERS.get(path.suffix.lower())
        if (not viewer or not root.is_absolute() or root == Path("/") or not path.is_relative_to(root)
                or ".." in path.parts or str(path) != raw or re.search(r"[\\\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]", raw)):
            raise denied
        # Check parents from the root down before looking up a child through any of them.
        if any(not stat.S_ISDIR(p.lstat().st_mode) for p in reversed(path.parents)):
            raise denied
        if not stat.S_ISREG(path.lstat().st_mode):
            raise denied
    except (OSError, UnicodeError) as exc:
        raise denied from exc
    try:
        run(["/usr/bin/open", "-a", viewer, raw], cwd="/", stdin=DEVNULL, stdout=DEVNULL, stderr=DEVNULL,
            check=True, timeout=5)
    except (CalledProcessError, OSError) as exc:
        raise ChatFileError(t("dispatch.file.unavailable")) from exc
    except TimeoutExpired as exc:
        # The viewer might have started. Keep the journal's outcome uncertain, never retry automatically.
        raise RuntimeError(t("dispatch.file.timeout")) from exc
